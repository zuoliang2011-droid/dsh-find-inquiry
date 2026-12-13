"""Standalone visual report. Keep original workbook and evidence intact."""
import io
import os
import re
import tempfile
import zipfile
from pathlib import Path
from PIL import Image,ImageOps
import xlsxwriter
import books
import workflow as wf


def render(path,items,folder,reference=None):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    if path.parent.is_symlink() or (hasattr(path.parent,'is_junction') and path.parent.is_junction()):
        raise ValueError('图文结果目录不能为链接')
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        output=Path(tmp)/'visual.xlsx'
        anchors=0
        with xlsxwriter.Workbook(output,{'strings_to_urls':False,'strings_to_formulas':False,'constant_memory':True}) as wb:
            def style(bg,fg='#1E354B',bold=False,size=10,**kw):
                return wb.add_format(dict(font_name='微软雅黑',font_size=size,bold=bold,font_color=fg,bg_color=bg,align='center',valign='vcenter',text_wrap=True,border=1,border_color='#DCE5EB',**kw))
            top=style('#153451','#FFFFFF',True,15)
            sub=style('#EAF3F7','#284F69',False,10)
            head=style('#1B716D','#FFFFFF',True)
            minor=style('#305574','#FFFFFF',True)
            text=[style('#FFFFFF'),style('#F4F8FA')]
            price=style('#EDF7F2','#11654F',True,12,num_format='"¥"#,##0.00')
            ref=style('#FFF5E1','#854D10',True,12,num_format='"¥"#,##0.00')
            warn=style('#FFF4E8','#884318',True)
            ok=style('#E7F5F2','#176258',True)
            url=style('#EDF4FF','#175AAD',True,10,underline=1)
            def page(name,title,subtitle,widths,headers,rows):
                s=wb.add_worksheet(name)
                s.hide_gridlines(2);s.freeze_panes(3,2);s.set_zoom(80);s.set_landscape();s.fit_to_pages(1,0);s.repeat_rows(0,2)
                s.set_tab_color('#1B716D' if name=='图文结果' else '#305574')
                for k,width in enumerate(widths):s.set_column(k,k,width)
                s.set_row(0,34);s.set_row(1,29);s.set_row(2,32)
                s.merge_range(0,0,0,min(6,len(headers)-1),title,top)
                s.merge_range(1,0,1,min(6,len(headers)-1),subtitle,sub)
                if len(headers)>7:
                    s.merge_range(0,7,0,len(headers)-1,'商品信息与核验记录',top)
                    s.merge_range(1,7,1,len(headers)-1,'价格以取证时点为准。未确认的规格、运费、优惠和包装数据需另行核实。',sub)
                for k,name in enumerate(headers):s.write(2,k,name,head if k<7 else minor)
                s.autofilter(2,0,rows+2,len(headers)-1)
                return s
            def insert(s,n,k,pic,w,h,fmt,missing='未留图'):
                nonlocal anchors
                s.write(n,k,'' if pic else missing,fmt)
                if not pic:return
                with Image.open(pic) as src:
                    im=ImageOps.exif_transpose(src).convert('RGB')
                    im.thumbnail((w*3,h*3),Image.Resampling.LANCZOS)
                    buf=io.BytesIO();im.save(buf,format='JPEG',quality=90,optimize=True);buf.seek(0)
                    scale=min(w/im.width,h/im.height,1)
                    s.insert_image(n,k,'evidence.jpg',dict(image_data=buf,x_scale=scale,y_scale=scale,x_offset=round(5+(w-im.width*scale)/2),y_offset=round(6+(h-im.height*scale)/2),object_position=1))
                    anchors+=1
            def image(item,k):
                f=item.get(k)
                if not f:return None
                return books.safe_file(folder/('原图' if k=='image' else '证据'),f)
            def link(s,n,c,item,fmt):
                target=item.get('link')
                if target and books.link_ok(target):s.write_url(n,c,target,url,'查看商品')
                else:s.write(n,c,'待核实',fmt)
            main=page('图文结果','批量找货与包装询价  /  '+str(len(items))+' 项','左侧原图与本轮候选图对照。绿色为规格同屏价，浅橙色为页面参考价。查看大图请切换至「询价证据」。',
                [10,23,25,27,25,16,21,19,16,22,18,17,38,39,16,18],
                ['原行','商品 / 编号','需求原图','本轮候选图','核对规格','商品价格（元）','价格口径','店铺','商品链接','本轮询价','外箱长×宽×高\n厘米','含包装毛重\n公斤','商家回复 / 处理建议','价格依据 / 规格差异','证据','来源表'],len(items))
            evidence=page('询价证据','本轮商品、规格与会话证据','图片仅对应本轮。缺少截图的单元格保留说明，历史样表请单独查看。',
                [10,22,21,20,25,34,34,34,34,34,34],['原行','商品 / 店铺','规格','商品链接','核验状态','候选商品图','规格图','价格凭证','商家最终回复','会话 / 追问','商家首答'],len(items))
            for n,item in enumerate(items,3):
                fmt=text[n%2];main.set_row(n,144);evidence.set_row(n,378)
                name=item.get('display') or item.get('title') or '图片商品'
                code=item.get('item_code') or re.sub('^.*/','',item.get('source_url','').split('?')[0].rstrip('/'))
                merchant=item.get('merchant') or '待核对'; variant=item.get('variant') or '待核对'
                contact=item.get('contact') or books.LABELS.get(item.get('state'),'待核实')
                main.write(n,0,item['row'],fmt);main.write(n,1,name[:140]+('\n'+code if code.isdigit() else ''),fmt)
                insert(main,n,2,image(item,'image'),160,178,fmt,'原图缺失')
                insert(main,n,3,image(item,'product_photo'),174,178,fmt,'候选图待补')
                main.write(n,4,variant,fmt)
                kind=item.get('price_type') or '价格待核实'
                if item.get('price'):
                    main.write_number(n,5,float(item['price']),price if kind=='选中规格价' and item.get('price_photo') else ref)
                else:main.write(n,5,'待核实',warn)
                main.write(n,6,kind,fmt);main.write(n,7,merchant,fmt);link(main,n,8,item,fmt)
                main.write(n,9,contact,ok if contact=='本轮正文已确认' else warn)
                main.write(n,10,item.get('package_size') or '待核实',fmt)
                main.write(n,11,item.get('package_weight') or '待核实',fmt if item.get('package_weight') else warn)
                main.write(n,12,'\n'.join(dict.fromkeys(str(x) for x in (item.get('reply'),item.get('reason'),item.get('order_note')) if x))[:1000] or '尚未核实',fmt)
                main.write(n,13,item.get('price_note') or '请核实所选规格和价格',fmt)
                main.write_url(n,14,"internal:'询价证据'!F"+str(n+1),url,'查看大图');main.write(n,15,item['sheet'],fmt)
                evidence.write(n,0,item['row'],fmt);evidence.write(n,1,name[:86]+'\n'+merchant,fmt);evidence.write(n,2,variant,fmt);link(evidence,n,3,item,fmt);evidence.write(n,4,contact,fmt)
                for k,key in enumerate(('product_photo','sku_photo','price_photo','reply_photo','chat_photo','first_reply_photo'),5):
                    insert(evidence,n,k,image(item,key),224,488,fmt,'未取得该项截图')
            if reference:
                old=page('参考样表原证据','历史样表  /  仅供对照','此页价格和截图来自所提供的历史样表，店铺、规格或活动可能不同，不作为本轮报价或发送回执。',
                    [10,23,17,30,34,34,34,34,34],['原行','历史选项','样表规格价（元）','差异说明','历史候选图','历史规格图','历史最终回复','历史会话','历史首答'],len(reference))
                for n,(row,title,amount,remark,photos) in enumerate(reference,3):
                    fmt=text[n%2];old.set_row(n,378);old.write(n,0,row,fmt);old.write(n,1,title,fmt);old.write_number(n,2,amount,ref);old.write(n,3,remark,fmt)
                    for k,pic in enumerate(photos,4):insert(old,n,k,pic,224,488,fmt,'样表未附')
        with zipfile.ZipFile(output) as book:
            wf.require(book.testzip() is None,'图文结果压缩校验失败')
            actual=sum(len(books.parse(book.read(n))) for n in book.namelist() if re.fullmatch(r'xl/drawings/drawing\d+\.xml',n))
            wf.require(actual==anchors,'图文结果图片锚点不匹配')
            for i in (1,2):
                sheet=books.parse(book.read('xl/worksheets/sheet'+str(i)+'.xml'))
                wf.require(len(sheet.find(books.M+'sheetData'))==len(items)+3,'图文结果行数不符')
        os.replace(output,path)
    return {'visual':str(path),'images':anchors}
