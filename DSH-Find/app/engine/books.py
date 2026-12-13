"""Read by original sheet/row and build verified copies without resaving source drawings."""
import hashlib
import io
import os
import re
import tempfile
import zipfile
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

import xlsxwriter
from lxml import etree as ET
from xlsxwriter.utility import xl_col_to_name
from PIL import Image
import ozon_excel_import as ox
import workflow as wf

M = '{' + ox._NS['main'] + '}'
R = '{' + ox._NS['r'] + '}'
PKG = '{' + ox._NS['rel'] + '}'
CT = '{http://schemas.openxmlformats.org/package/2006/content-types}'
OFFICE = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
FIELDS = ('state','merchant','variant','link','package_size','package_weight','order_note','reply','reason','price','price_type','price_note','contact')
HEAD = ('进度','店铺','核对规格','商品链接','外箱长宽高（厘米）','毛重（公斤）','尺寸备注','商家原话','待核实 / 说明','商品价格（元）','价格口径','价格依据','本轮询价')
LABELS = dict(ready='待找货', no_match='未找到合适的商品', needs_image='待补图', needs_review='待核实', awaiting_approval='待授权', waiting_reply='待回复', followup='待追问', writeback='待写回', finished='已核验写回', paused='暂停', reconcile='回执待核对', revisit_in_progress='回访中')


def parse(data):
    return ET.fromstring(data, ET.XMLParser(resolve_entities=False, no_network=True))


def xml(node):
    return ET.tostring(node, encoding='UTF-8', xml_declaration=True, standalone=True)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def col(n):
    return xl_col_to_name(n - 1)


def safe_file(root, relative):
    path = (root / relative).resolve(strict=True)
    wf.require(path.is_relative_to(root.resolve()) and path.is_file(), '文件须在本批次指定目录内')
    return path


def link_ok(url):
    p = urlsplit(url)
    return p.scheme == 'https' and (p.hostname or '').split('.')[-2:] in (['yangkeduo','com'], ['pinduoduo','com']) and not p.username and len(url) < 2000 and not re.search(r'[\s\\]', url)


def read_rows(source, image_dir):
    rows, headers, warnings = [], {}, []
    with zipfile.ZipFile(source) as z:
        wf.require(sum(i.file_size for i in z.infolist()) <= 512*1024**2 and len(z.namelist()) <= 20000, '解包内容过大，请拆表')
        wf.require(len(z.namelist()) == len(set(z.namelist())) and 'xl/vbaProject.bin' not in z.namelist(), '请使用普通无宏 xlsx')
        sheets = parse(z.read('xl/workbook.xml')).find(M+'sheets')
        for si, sheet in enumerate(sheets, 1):
            name = sheet.get('name')
            if sheet.get('state', 'visible') != 'visible' or name == '询价证据':
                warnings.append(f'{name} 未处理隐藏表或结果页')
                continue
            try:
                cells, images = ox._read_sheet(z, si-1)
            except (KeyError, ox.WorkbookUnreadable) as exc:
                warnings.append(f'{name} 需核实 {exc}')
                continue
            header, cols = ox._locate_columns(cells, images)
            if not header and cells:
                first = min(cells)
                if not images.get(first) and len(cells[first]) == 1 and next(iter(cells[first].values())).strip() in ('商品名称','名称','标题','图片','主图'):
                    header = first
            if header:
                for idx, label in cells[header].items():
                    label = label.strip().lower()
                    for key, names in [('image',('图片','产品图','商品图片','商品图','主图','产品图片','image','photo')),('title',ox._TITLE_HEADERS),('specs',ox._SPEC_HEADERS),('url',ox._URL_HEADERS)]:
                        if label in names:
                            cols[key] = idx
            if not images and not any(any(k in text for k in ('商品','名称','标题','图片','主图','链接','型号','规格')) for text in cells.get(header,{}).values()) and 'url' not in cols:
                warnings.append(f'{name} 未识别到商品列或嵌入图片')
                continue
            headers[str(si)] = header
            for row in sorted(set(cells) | set(images)):
                if row <= header:
                    continue
                values = cells.get(row, {})
                def value(key):
                    return values.get(cols.get(key), '').strip()
                title, url = value('title'), value('url')
                # Shipping dimensions are estimates for freight, not the SKU being sourced.
                spec_columns={str(v).strip().lower():k for k,v in cells.get(header,{}).items()}
                variant=' '.join(dict.fromkeys(values.get(spec_columns[k],'').strip() for k in
                    ('规格','商品规格','产品规格','型号','款式','颜色','尺码','商品尺寸','产品尺寸','尺寸','sku','spec') if k in spec_columns and values.get(spec_columns[k],'').strip()))
                if not (title or url or variant or images.get(row)):
                    continue
                index = cols.get('image')
                if not header and len(images.get(row, {})) > 1:
                    index = None
                if index is None and len(images.get(row, {})) == 1:
                    index = next(iter(images[row]))
                item = dict(sheet=name, sheet_index=si, row=row, title=title, source_url=url, variant=variant,
                            image_ref=f'{col(index)}{row}' if index else '', image='', image_sha256='')
                try:
                    media = wf.save_row_image(images,si,row,index,image_dir)
                    with Image.open(media['image']) as img:
                        img.verify()
                    item.update(image=Path(media['image']).name, image_sha256=media['sha256'])
                except (ValueError, OSError, SyntaxError) as exc:
                    item['image_error'] = '请补交该行原图' if isinstance(exc,OSError) else str(exc)
                rows.append(item)
    wf.require(rows, '没有可导入的商品行，请使用含嵌入图片、商品名称或链接的 .xlsx。'+' '.join(warnings))
    return rows, headers, warnings


def strings(result):
    values = [str(result.get(key,'') or '') for key in FIELDS]
    values[0] = LABELS.get(values[0],values[0])
    wf.require(all(len(s) < 32000 and not re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]',s) for s in values), '结果含非法字符或内容过长')
    wf.require(not values[3] or link_ok(values[3]), '请核实拼多多 HTTPS 商品链接')
    return values


def inline(row, address, value):
    c = ET.SubElement(row,M+'c',r=address,t='inlineStr')
    ET.SubElement(ET.SubElement(c,M+'is'),M+'t').text = value


def original_rows(z, updated, si, header, items):
    part = ox._sheet_part(z,si-1)
    sheet = parse(z.read(part))
    data = sheet.find(M+'sheetData')
    rows = {int(row.get('r')):row for row in data.findall(M+'row')}
    last = max([0]+[ox._column_index(re.match('[A-Z]+',c.get('r'))[0]) for c in data.iter(M+'c')]+[ox._column_index(re.search('[A-Z]+',a.get('ref').split(':')[-1])[0]) for a in sheet.iter(M+'mergeCell')])
    wf.require(last+len(HEAD) <= 16384,'源表右侧没有可用结果列')
    groups = defaultdict(list)
    for item in items:
        groups[item['row']].append(strings(item))
    if header:
        groups[header] = [HEAD]
    links = sheet.find(M+'hyperlinks')
    relpath = str(Path(part).parent.as_posix())+'/_rels/'+Path(part).name+'.rels'
    rels = parse(z.read(relpath)) if relpath in z.namelist() else ET.Element(PKG+'Relationships',nsmap={None:PKG[1:-1]})
    new_links = 0
    for n, group in sorted(groups.items()):
        if n not in rows:
            row = ET.Element(M+'row',r=str(n))
            pos = next((i for i,r in enumerate(data) if int(r.get('r')) > n), len(data))
            data.insert(pos,row)
            rows[n]=row
        row=rows[n]
        row.attrib.pop('spans',None)
        for j, values in enumerate(zip(*group),1):
            address=col(last+j)+str(n)
            text='\n'.join(dict.fromkeys(v for v in values if v))
            inline(row,address,text)
            if j==4 and n!=header and text and '\n' not in text:
                if links is None:
                    links=ET.Element(M+'hyperlinks')
                    after='printOptions pageMargins pageSetup headerFooter rowBreaks colBreaks customProperties cellWatches ignoredErrors smartTags drawing legacyDrawing legacyDrawingHF picture oleObjects controls webPublishItems tableParts extLst'.split()
                    sheet.insert(next((i for i,e in enumerate(sheet) if e.tag in {M+k for k in after}),len(sheet)),links)
                key=f'rDshLink{n}'
                wf.require(not any(r.get('Id')==key for r in rels),'已有找图结果，请从原件重新生成')
                ET.SubElement(rels,PKG+'Relationship',Id=key,Type=OFFICE+'hyperlink',Target=text,TargetMode='External')
                ET.SubElement(links,M+'hyperlink',{'ref':address,R+'id':key})
                new_links+=1
    if new_links:
        updated[relpath]=xml(rels)
    dim=sheet.find(M+'dimension')
    if dim is not None:
        dim.set('ref',f'A1:{col(last+len(HEAD))}{max(rows)}')
    updated[part]=xml(sheet)
    return part, last


def evidence_sheet(items, folder):
    stream = io.BytesIO()
    with xlsxwriter.Workbook(stream, {'constant_memory':True,'strings_to_formulas':False,'strings_to_urls':False}) as wb:
        sheet=wb.add_worksheet('询价证据')
        sheet.freeze_panes(1,2)
        sheet.set_column(0,1,14)
        sheet.set_column(2,2+len(HEAD)+5,30)
        sheet.set_column(9,10,42)
        sheet.write_row(0,0,('工作表','原行号',*HEAD,'原图','候选图 / 无匹配证据','规格截图','商家回复截图','价格凭证','会话截图','商家首答'))
        sheet.autofilter(0,0,len(items),len(HEAD)+8)
        for n,item in enumerate(items,1):
            sheet.set_row(n,320)
            sheet.write_row(n,0,[item['sheet'],item['row'],*strings(item)])
            if item.get('link'):
                sheet.write_url(n,5,item['link'],string='查看商品')
            candidate_key='search_photo' if item.get('state')=='no_match' else 'product_photo'
            for k, filename in enumerate(item.get(field) for field in ('image',candidate_key,'sku_photo','reply_photo','price_photo','chat_photo','first_reply_photo')):
                if not filename:
                    continue
                path=safe_file(folder/('证据' if k else '原图'),filename)
                target=io.BytesIO()
                with Image.open(path) as picture:
                    picture.thumbnail((610,1240))
                    scale=min(200/picture.width,410/picture.height,1)
                    picture.convert('RGB').save(target,'PNG')
                sheet.insert_image(n,2+len(HEAD)+k,'evidence.png',{'image_data':target,'x_offset':3,'y_offset':4,'x_scale':scale,'y_scale':scale})
    return zipfile.ZipFile(stream)


def export(source, folder, items, headers, output):
    updated={}
    checks=[]
    with zipfile.ZipFile(source) as z, evidence_sheet(items,folder) as ev:
        book=parse(z.read('xl/workbook.xml'))
        sheets=book.find(M+'sheets')
        wf.require(not any(s.get('name')=='询价证据' for s in sheets),'所选工作簿已含询价证据，请使用未回填的原件')
        rels=parse(z.read('xl/_rels/workbook.xml.rels'))
        types=parse(z.read('[Content_Types].xml'))
        for si in sorted({i['sheet_index'] for i in items}):
            group=[i for i in items if i['sheet_index']==si]
            part,last=original_rows(z,updated,si,headers[str(si)],group)
            checks.append((part,last,group))
        key='rDshEvidence'
        wf.require(not any(r.get('Id')==key for r in rels),'源表已含结果关系')
        sheet_id=str(max(int(s.get('sheetId')) for s in sheets)+1)
        ET.SubElement(sheets,M+'sheet',{'name':'询价证据','sheetId':sheet_id,R+'id':key})
        ET.SubElement(rels,PKG+'Relationship',Id=key,Type=OFFICE+'worksheet',Target='worksheets/dsh.xml')
        def override(part,kind):
            ET.SubElement(types,CT+'Override',PartName='/'+part,ContentType='application/vnd.openxmlformats-officedocument.'+kind+'+xml')
        override('xl/worksheets/dsh.xml','spreadsheetml.worksheet')
        ev_sheet=parse(ev.read('xl/worksheets/sheet1.xml'))
        for c in ev_sheet.iter(M+'c'):
            c.attrib.pop('s',None)
        updated['xl/worksheets/dsh.xml']=xml(ev_sheet)
        for part in ev.namelist():
            if part.startswith('xl/media/'):
                updated[part.replace('media/image','media/dshImage')]=ev.read(part)
            elif part.startswith(('xl/worksheets/_rels/','xl/drawings/')):
                name=part.replace('sheet1.xml','dsh.xml').replace('drawing1.xml','dsh.xml')
                if part.endswith('.rels'):
                    root=parse(ev.read(part))
                    for r in root:
                        if r.get('TargetMode')!='External':
                            r.set('Target',r.get('Target').replace('drawing1.xml','dsh.xml').replace('media/image','media/dshImage'))
                    updated[name]=xml(root)
                else:
                    updated[name]=ev.read(part)
        if 'xl/drawings/dsh.xml' in updated:
            override('xl/drawings/dsh.xml','drawing')
            if not any(t.get('Extension')=='png' for t in types):
                ET.SubElement(types,CT+'Default',Extension='png',ContentType='image/png')
        updated['xl/workbook.xml']=xml(book)
        updated['xl/_rels/workbook.xml.rels']=xml(rels)
        updated['[Content_Types].xml']=xml(types)
        wf.require(not any('/dsh' in name for name in set(updated) & set(z.namelist())), '源表有重名证据对象')
        with tempfile.TemporaryDirectory(dir=output.parent) as temp:
            tmp=Path(temp)/'result.xlsx'
            with zipfile.ZipFile(tmp,'w',compression=zipfile.ZIP_DEFLATED) as out:
                for name in z.namelist():
                    if name not in updated:
                        out.writestr(name,z.read(name))
                for name,data in updated.items():
                    out.writestr(name,data)
            with zipfile.ZipFile(tmp) as out:
                wf.require(out.testzip() is None,'结果副本压缩校验失败')
                for name in z.namelist():
                    if name.startswith(('xl/media/','xl/drawings/','xl/cellimages')):
                        wf.require(z.read(name)==out.read(name),'原图未完整保留')
                for part,last,group in checks:
                    sheet=parse(out.read(part))
                    actual={c.get('r'):c.findtext(M+'is/'+M+'t','') for c in sheet.iter(M+'c') if c.get('t')=='inlineStr'}
                    grouped=defaultdict(list)
                    for item in group:
                        grouped[item['row']].append(strings(item))
                    for number,rows in grouped.items():
                        for j,values in enumerate(zip(*rows),1):
                            expected='\n'.join(dict.fromkeys(v for v in values if v))
                            wf.require(actual.get(col(last+j)+str(number))==expected,'回填区域未通过回读')
                evidence=parse(out.read('xl/worksheets/dsh.xml'))
                wf.require(len(evidence.find(M+'sheetData'))==len(items)+1,'证据行数不符')
                wf.require(len(list(evidence.iter(M+'hyperlink')))==sum(bool(i.get('link')) for i in items),'商品链接回读失败')
                images=sum(bool(i.get(k)) for i in items for k in ('image','product_photo','search_photo','sku_photo','reply_photo','price_photo','chat_photo','first_reply_photo'))
                if images:
                    drawing=parse(out.read('xl/drawings/dsh.xml'))
                    wf.require(len(drawing)==images,'证据图锚点数不符')
                    for rel in parse(out.read('xl/drawings/_rels/dsh.xml.rels')):
                        wf.require(out.read('xl/'+rel.get('Target').removeprefix('../')).startswith(b'\x89PNG'),'证据图损坏')
            os.replace(tmp,output)
    return digest(output)
