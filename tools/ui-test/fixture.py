"""Synthetic acceptance run. No phone, original files or model credentials involved."""
from pathlib import Path
from datetime import datetime, timedelta, timezone
import json, sys, io, os
from PIL import Image
import xlsxwriter
import batches, server

op=sys.argv[1]
if op=='import':
    batches.INBOX.mkdir(parents=True, exist_ok=True)
    with xlsxwriter.Workbook(batches.INBOX/'厨房用品 · 看板验收样表.xlsx') as book:
        sheet=book.add_worksheet('选品清单')
        sheet.write_row(0,0,['商品名称','图片','规格'])
        for i,name in enumerate(['透明保鲜盒','陶瓷杯','不锈钢汤勺','双层便当盒','可叠放密封罐','玻璃量杯','原木锅铲','硅胶杯垫','调料架','滤水盆'],1):
            sheet.write(i,0,name)
            if i!=9:
                buf=io.BytesIO()
                Image.new('RGB',(12,12),'#2386ce').save(buf,'PNG')
                sheet.insert_image(i,1,'source.png',{'image_data':buf})
    server.import_excel()
else:
    key=batches.catalog()['batches'][0]['batch']
    b=batches.Batch.load(key)
    jobs=list(b.rows)
    if op=='advance':
        for job in jobs[:4]:
            server.row_task(key,job,'checkpoint',0,{'queue_state':'writeback','reason':'测试样本'})
        server.batch_control(key,'export')
        b.call('batch-mode',mode='packaging_inquiry')
        packet=dict(buyer=b.buyer,serial='test-usb',merchant='模拟店铺',conversation='模拟店铺',goods_id='123',image_sha256=b.rows[jobs[4]]['image_sha256'],link='https://mobile.yangkeduo.com/goods.html?goods_id=123',text='请问包装尺寸？')
        frozen=b.call('freeze',jobs[4],packet,phase='first')
        scope=dict(phase='first',digest=frozen['digest'],serial='test-usb')
        b.call('authorize',jobs[4],minutes=15,**scope)
        for segment in ('link','image','text'):
            b.call('begin',jobs[4],segment=segment,**scope)
            b.call('settle',jobs[4],segment=segment,evidence='local-fixture-'+segment,sent_at=None,**scope)
        server.row_task(key,jobs[6],'checkpoint',0,{'queue_state':'needs_review','reason':'候选商品与原图规格不一致'})
        server.row_task(key,jobs[5],'reserve',0,{'kind':'candidate'})
    elif op=='pause':
        server.batch_control(key,'pause','手机已断开，请核对设备连接')
    elif op=='resume':
        server.batch_control(key,'resume')
        server.row_task(key,jobs[5],'reserve',1,{'kind':'image_search'})
    elif op=='queue':
        server.batch_control(key,'queue')
    elif op=='previous':
        d=json.loads(Path(os.environ['SOURCING_PROGRESS_PATH']).read_text(encoding='utf8'))
        d['run']='earlier-run'
        batches.save(Path(os.environ['SOURCING_PROGRESS_PATH']),d)
    else:
        raise ValueError(op)
