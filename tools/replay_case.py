"""Local report regeneration. Never included in the portable bundle."""
import json,sqlite3,tempfile,shutil,os
from pathlib import Path
from contextlib import closing
import visual,books,batches,phone
root=Path('D:/AI开发项目/电商工作流/AI找图询价-实时看板版-Windows-x64/DSH-Find/工作区/批次/7843426956954e0d/测试12.12-1-f92e8768')
base=Path(__file__).resolve().parent
folder=root/'01-过程'
meta=json.loads((folder/'manifest.json').read_text(encoding='utf8'))
report=json.loads((root/'02-结果/results.json').read_text(encoding='utf8'))
assert report['batch']==meta['key']=='7e5494b83967c530dee0'
items=report['jobs']
assert [i['row'] for i in items]==[2,3,4,5]
with closing(sqlite3.connect((root.parent/'inquiry.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
    for item in items:
        cp=json.loads(db.execute('SELECT payload FROM progress WHERE job=?',(item['job'],)).fetchone()[0])
        item.update({k:cp['candidate'][k] for k in ('merchant','link','variant')})
        assert books.link_ok(item['link'])
        item['item_code']=item['source_url'].split('/')[-1]
        assert item['item_code'] in ('6108610231','6428417795','5278891433','5705636335')
items[0].update(display='仿真螺旋树',price='68.52',price_type='选中规格价',price_note='本轮详情截图显示 100CM 已选，大促价 ¥68.52。颜色与原需求有差异，需确认。',price_photo=items[0]['product_photo'],contact='历史回复\n本轮未发问',package_size='105 × 30 × 30')
items[1].update(display='小黑猫文具大礼包',price='18.75',price_type='页面参考价',price_note='本轮详情页标价。缺少 228 件套选中同屏价，不能按 ¥18.75 确认采购。30 × 24 × 11 为礼袋尺寸。',price_photo=items[1]['product_photo'],contact='历史回复\n未取得毛重')
card='s1-r4-d3bc26f191194bb39ff312615296bef3.png'
items[2].update(display='艾锐盾电刨',price='109.71',price_type='页面参考价',price_note='本轮艾锐盾五金商品卡标价。未证实为 14 件套成交价，不能套用历史其他店铺的规格价。',product_photo=card,price_photo=card,chat_photo=card,contact='仅链接已核实\n正文未确认',reason='先核对已发链接与原会话。确认 14 件套和刨刀数量后再补问含包装毛重及外箱尺寸，勿重发链接。')
items[3].update(display='电热毛巾架',price='93.80',price_type='页面参考价',price_note='本轮详情和店铺商品卡读屏均显示 ¥93.80。未留该款价格截图，未核准黑色、右出线及 485 × 880 mm 的组合价格。',contact='暂停\n无发送回执',reason='缺本轮候选截图。确认所选款式、出线方向和尺寸，并核对原会话，再询问包装重量与外箱尺寸。')
refs=[]
for n,title,price,note in [(2,'仿真螺旋树 · 100CM',80.40,'历史确认款式页。请与本轮大促价分开。'),(3,'小黑猫 · 大满贯 228件套',39.44,'历史选中 228 件套，不能用本轮商品首页价替代。'),(4,'电刨 · 加厚塑体 / 塑箱 / 14件套',118.54,'历史为源悉鹃五金配件专营店，与本轮店铺不同。'),(5,'电热毛巾架 · 置物架 50cm 参考款',268.83,'历史参考款，不能替代本轮梯子款。')]:
    photos=[base/f'sample-{c}{n}.png' for c in 'FGHIJ']
    refs.append((n,title,price,note,[p if p.is_file() else None for p in photos]))
assert sum(bool(p) for r in refs for p in r[-1])==13
out=base.parent/'测试12.12-1-图价与询价核对.xlsx'
print(visual.render(out,items,folder,refs))
# Rehearse only local planning on an isolated ledger. No device imports or operations.
with tempfile.TemporaryDirectory(dir=base) as scratch:
    batches.ROOT=Path(scratch)
    copy=batches.ROOT/'批次'/'本地验证'/root.name
    copy.mkdir(parents=True)
    shutil.copytree(folder,copy/'01-过程')
    with closing(sqlite3.connect((root.parent/'inquiry.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as source,closing(sqlite3.connect(copy.parent/'inquiry.sqlite3')) as target:
        source.backup(target)
    b=batches.Batch(copy)
    print('read-only summary of copy',b.outcome()['inquiry_summary'])
    class OfflinePlan(phone.Phone):
        def active(self,*args):return True
        def current(self,*args):raise AssertionError('offline only')
    for item,expected in zip(items[2:],['text','link']):
        j=item['job'];status=b.task(j);record=status['rounds'][0];q=record['payload']
        assert status['paused']
        b.call('resume',j,version=status['version'])
        result=OfflinePlan().prepare_question(b,j,q['serial'],{k:q[k] for k in ('merchant','conversation','goods_id','link')})
        print(item['row'],result['next_segment'],result['prepared_only'],len(b.task(j)['rounds'][0]['receipts']))
        assert result['next_segment']==expected
