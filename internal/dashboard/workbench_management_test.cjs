'use strict';
const {test}=require('node:test'),assert=require('node:assert/strict'),http=require('node:http'),fs=require('node:fs'),path=require('node:path');
const {chromium}=require('../../.tools/js/node_modules/playwright-core');

test('account pages keep selections, clear on filters, freeze imports; gift pool masks codes',async()=>{
  const web=path.join(__dirname,'web'),calls=[],errors=[];
  const all=Array.from({length:45},(_,i)=>({id:'fixture-'+i,email:'sample'+i+'@example.test',password:'SyntheticFixture!',region:i%2?'CN':'US',created_at:1795881600-i,metadata:{phone:'+1555000'+String(i).padStart(4,'0')},activated:true,status:{running:true,authenticated:true}}));
  let gifts=[];
  const server=http.createServer(async(req,res)=>{
    const url=new URL(req.url,'http://localhost');
    if(url.pathname.startsWith('/api/')){
      let raw='';for await(const chunk of req)raw+=chunk;const body=raw?JSON.parse(raw):null;calls.push({path:url.pathname,body});
      assert.equal(req.headers['x-app-token'],'fixture-token');let result={};
      if(url.pathname==='/api/workbench/accounts'){
        const q=url.searchParams;let rows=all.filter(a=>(!q.get('region')||a.region===q.get('region'))&&(!q.get('q')||a.email.includes(q.get('q'))));
        const size=Number(q.get('size')),pages=Math.max(1,Math.ceil(rows.length/size)),page=Math.min(Number(q.get('page')),pages);
        if(q.get('ids')){const from=Number(q.get('from')||1),to=Number(q.get('to')||pages);result={ids:rows.slice((from-1)*size,to*size).map(a=>a.id),total:rows.length};}
        else result={items:rows.slice((page-1)*size,page*size),page,size,pages,total:rows.length};
      }else if(url.pathname==='/api/workbench/gifts'){
        if(body){gifts=[{id:'fixture-card',tail:body.codes.slice(-4),state:'available',country:'US'}];result={added:1,duplicates:0};}else result=gifts;
      }else if(url.pathname==='/api/workbench/profile')result={registration:{},resources:{},backup:{retention:2,intervalMinutes:60}};
      else if(url.pathname==='/api/workbench/batches'||url.pathname==='/api/workbench/families')result=[];
      else if(url.pathname==='/api/workbench/proxies')result={nodes:[],subscriptions:[],coreAvailable:true};
      else if(url.pathname==='/api/workbench/backups')result={backups:[]};
      else if(url.pathname==='/api/workbench/handoffs')result={ok:true};
      res.setHeader('Content-Type','application/json');res.end(JSON.stringify(result));return;
    }
    const file=url.pathname==='/'?'workbench.html':url.pathname.slice(1);
    if(!['workbench.html','workbench.js','workbench.css'].includes(file)){res.writeHead(404);res.end();return;}
    res.setHeader('Content-Type',file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':'text/html');res.end(fs.readFileSync(path.join(web,file),'utf8').replace('__APP_TOKEN__','fixture-token'));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try{
    const page=await browser.newPage({viewport:{width:1600,height:1000}});page.on('pageerror',e=>errors.push(e.message));
    const origin='http://127.0.0.1:'+server.address().port;
    await page.route('**/*',route=>route.request().url().startsWith(origin)?route.continue():route.abort());
    await page.goto(origin);await page.locator('#pageSummary').getByText('共 45 个',{exact:false}).waitFor();
    assert.equal(await page.locator('#accountRows tr').count(),20);
    await page.locator('#selectAll').check();assert.equal(await page.locator('#selectionCount').textContent(),'已选 20');
    await page.locator('#nextPage').click();await page.locator('#pageNumber').getByText('2 / 3',{exact:true}).waitFor();
    assert.equal(await page.locator('#accountRows input:checked').count(),0);
    await page.locator('#accountRows input').first().check();assert.equal(await page.locator('#selectionCount').textContent(),'已选 21');
    await page.locator('#previousPage').click();await page.locator('#pageNumber').getByText('1 / 3',{exact:true}).waitFor();
    assert.equal(await page.locator('#accountRows input:checked').count(),20);
    await page.locator('#filterRegion').selectOption('US');await page.locator('#pageSummary').getByText('共 23 个',{exact:false}).waitFor();
    assert.equal(await page.locator('#selectionCount').textContent(),'未选择账户');
    await page.locator('#selectFiltered').click();await page.locator('#selectionCount').getByText('已选 23',{exact:true}).waitFor();
    await page.locator('#importSelected').click();await page.locator('#notice').getByText('已提交 23 个所选账号',{exact:false}).waitFor();
    const imported=calls.find(c=>c.path==='/api/workbench/handoffs');assert.deepEqual(imported.body.accounts,all.filter(a=>a.region==='US').map(a=>a.id).sort());
    await page.locator('#clearSelection').click();await page.locator('#pageSize').selectOption('10');await page.locator('#pageNumber').getByText('1 / 3',{exact:true}).waitFor();
    await page.locator('#selectRange').click();await page.locator('#rangeFrom').fill('2');await page.locator('#rangeTo').fill('3');await page.locator('#applyRange').click();await page.locator('#selectionCount').getByText('已选 13',{exact:true}).waitFor();
    await page.locator('nav a[href="#family"]').click();await page.locator('#giftImportOpen').click();
    const code='X'+'A'.repeat(15);await page.locator('#giftCodes').fill(code);await page.locator('#giftImport').click();await page.locator('#giftCards').getByText('•••• AAAA',{exact:true}).waitFor();
    assert.equal(await page.locator('#giftCodes').inputValue(),'');assert.equal((await page.locator('body').innerText()).includes(code),false);
    await page.locator('nav a[href="#accounts"]').click();
    if(process.env.WORKBENCH_SCREENSHOT)await page.screenshot({path:process.env.WORKBENCH_SCREENSHOT});
    assert.deepEqual(errors,[]);
  }finally{await browser.close();await new Promise(resolve=>server.close(resolve));}
});
