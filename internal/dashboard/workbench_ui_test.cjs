'use strict';
const {test}=require('node:test'),assert=require('node:assert/strict'),http=require('node:http'),fs=require('node:fs'),path=require('node:path');
const {chromium}=require('../../.tools/js/node_modules/playwright-core');

test('workbench six pages use real API contracts, credentials, ordered resources and responsive layout',async()=>{
  const web=path.join(__dirname,'web'), calls=[];
  let failHero=false,failRate=false,heroGate=null,onHeroRequest=()=>{};
  const profile={version:1,registration:{browser_mode:'local',account_country:'US',captcha_solver:'yes',page_locale:'en-US',egress_mode:'local',local_browser_proxy:'http://127.0.0.1:7890'},resources:{heroConfigured:true,otpgmailConfigured:true,credentialFile:'fixture.dpapi'},phoneCountries:[],mailWarehouses:[],backup:{retention:2,intervalMinutes:60}};
  const accounts=[{id:'fixture',email:'sample@example.test',password:'Synthetic1!password',region:'US',created_at:1795881600,device_dir:'fixture/device',metadata:{name:'Mac · 示例设备',browserMode:'local',registrationProxy:'http://127.0.0.1:7890',phone:'+15550100100'},activated:true,status:{running:true,authenticated:true}}];
  const batch={id:'fixture-batch',kind:'create',created_at:1795881600,counts:{queued:1,running:0,succeeded:1,failed:0,needs_review:1,waiting:0,stopped:0},tasks:[
    {id:'done',ordinal:0,account_id:'fixture',state:'succeeded',stage:'keepalive',reason:'online_confirmed'},
    {id:'unknown',ordinal:1,state:'needs_review',stage:'create',reason:'purchase_requires_readback',retryable:false},
    {id:'queued',ordinal:2,state:'queued',stage:''}]};
  const server=http.createServer(async(req,res)=>{
    if(req.url.startsWith('/api/')){
      assert.equal(req.headers['x-app-token'],'fixture-token');let text='';for await(const chunk of req)text+=chunk;
      const body=text?JSON.parse(text):null;calls.push({url:req.url,body});res.setHeader('Content-Type','application/json');
      if(body?.action==='countries'&&body.provider==='hero'&&heroGate){onHeroRequest();await heroGate;}
      let result={};
      if(req.url.startsWith('/api/workbench/accounts?'))result={items:accounts,page:1,size:20,total:accounts.length,pages:1};
      else if(req.url==='/api/workbench/gifts')result=[];
      else if(req.url==='/api/workbench/accounts')result=accounts;
      else if(req.url==='/api/workbench/batches')result=body?{id:'created-batch'}:[batch];
      else if(req.url==='/api/workbench/profile')result=body?Object.assign(profile,body.profile):profile;
      else if(req.url==='/api/workbench/families')result=[];
      else if(req.url.startsWith('/api/workbench/account?id='))result={orders:[{provider:'otpgmail',kind:'mail',provider_order_id:'synthetic-order',state:'ready',currency:'VND',amount_minor:1234}],attempts:[]};
      else if(req.url==='/api/workbench/proxies')result={coreAvailable:true,subscriptions:[{id:'subscription-fixture',name:'测试订阅',updated_at:1795881600}],nodes:[{id:'node-'+ 'a'.repeat(64),name:'测试节点',protocol:'trojan',subscription_id:'subscription-fixture',check:{ok:true,exit:'192.0.2.20',at:1795881600}}],leases:[]};
      else if(req.url==='/api/workbench/catalog' && body.action==='displayRate'){if(failRate){res.statusCode=409;result={ok:false,reason:'display_rate_unavailable'};}else result={vndPerUsd:25000,updatedAt:Math.floor(Date.now()/1000),source:'https://otpgmail.net/api/rate'};}
      else if(req.url==='/api/workbench/catalog' && body.provider==='hero' && failHero){res.statusCode=409;result={ok:false,reason:'provider_response_invalid'};}
      else if(req.url==='/api/workbench/catalog' && body.provider==='otpgmail')result=[{provider:'otpgmail',service:'apple',id:'UA',iso:'UA',name:'Ukraine',price:140,currency:'VND',stock:10}];
      else if(req.url==='/api/workbench/catalog')result=body.action==='mailboxOffers'?{offers:[{warehouse:2,priceVnd:1234,stock:8}]}:[
        {provider:'hero',service:'wx',id:'117',iso:'PT',name:'葡萄牙',price:.05,currency:'USD',stock:10},
        {provider:'hero',service:'wx',id:'187',iso:'US',name:'美国',price:.02,currency:'USD',stock:30}];
      else if(req.url.startsWith('/api/action'))result=body.action==='storage-subscription'?{ok:true,subscription:{present:true,auto_renew:false}}:{ok:true,code:'123456',code_kind:'local',hide_at:new Date(Date.now()+800).toISOString()};
      else if(req.url.startsWith('/api/view'))result={devices:[{name:'合成设备',model:'Mac',installation:true}],storage:{total_bytes:50*1024**3,paid_bytes:50*1024**3,used_bytes:1024**3}};
      res.end(JSON.stringify(result));return;
    }
    const file=req.url==='/'?'workbench.html':req.url.slice(1);
    if(!['workbench.html','workbench.css','workbench.js'].includes(file)){res.writeHead(404);res.end();return;}
    res.setHeader('Content-Type',file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':'text/html');
    res.end(fs.readFileSync(path.join(web,file),'utf8').replace('__APP_TOKEN__','fixture-token'));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try{
    const context=await browser.newContext({viewport:{width:1440,height:960}}),page=await context.newPage(),errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    const origin='http://127.0.0.1:'+server.address().port;
    await page.route('**/*',route=>route.request().url().startsWith(origin)?route.continue():route.abort());
    await page.goto(origin);await page.locator('#accountRows').getByText('sample@example.test',{exact:true}).waitFor();
    assert.equal(await page.locator('h1').textContent(),'账户管理');
    assert.equal(await page.getByText('Synthetic1!password',{exact:true}).count(),1);
    assert.equal(await page.getByText('+15550100100',{exact:true}).count(),1);
    assert.equal(await page.locator('nav a').count(),6);
    await page.getByRole('button',{name:'获取',exact:true}).click();await page.locator('.code-value').waitFor();
    await page.waitForFunction(()=>!document.querySelector('.code-value'),null,{timeout:3000});
    await page.getByRole('checkbox',{name:'选择 sample@example.test',exact:true}).check();
    await page.getByRole('button',{name:'组建家庭',exact:true}).click();
    const family=calls.find(c=>c.body?.kind==='family');assert.deepEqual(family.body.accounts,['fixture']);
    assert.ok(!('organizer' in family.body));
    await page.getByRole('link',{name:'创建管理',exact:true}).click();
    await page.getByRole('button',{name:'供应商与资源',exact:true}).click();
    await page.getByRole('button',{name:'查询国家、价格与库存',exact:true}).click();
    const rows=page.locator('#countries .catalog-row');await rows.first().waitFor();
    assert.ok((await rows.nth(0).innerText()).includes('US$0.020'));
    // Pick the more expensive country first: display sorting must not reorder the user's queue.
    await rows.nth(1).getByRole('button',{name:'添加'}).click();await rows.nth(0).getByRole('button',{name:'添加'}).click();
    await page.getByRole('button',{name:'查询仓库',exact:true}).click();await page.getByText('US$0.04936',{exact:true}).waitFor();
    assert.equal(await page.getByText('US$0.04936',{exact:true}).getAttribute('title'),'原价 1234 VND');
    await page.locator('#phoneProvider').selectOption('otpgmail');
    assert.equal(await page.locator('#countries .catalog-row').count(),0);
    await page.getByRole('button',{name:'查询国家、价格与库存',exact:true}).click();
    await page.getByText('US$0.0056',{exact:true}).waitFor();
    failHero=true;
    await page.locator('#phoneProvider').selectOption('hero');
    assert.equal(await page.locator('#countries .catalog-row').count(),0);
    await page.getByRole('button',{name:'查询国家、价格与库存',exact:true}).click();
    await page.locator('#countries').getByText('供应商报价格式暂不可用，请稍后重试',{exact:true}).waitFor();
    assert.equal(await page.locator('#countries .catalog-row').count(),0);
    failHero=false;
    let releaseHero;
    heroGate=new Promise(resolve=>{releaseHero=resolve;});
    const heroRequested=new Promise(resolve=>{onHeroRequest=resolve;});
    await page.getByRole('button',{name:'查询国家、价格与库存',exact:true}).click();
    await heroRequested;
    await page.locator('#phoneProvider').selectOption('otpgmail');
    releaseHero();heroGate=null;
    await page.waitForFunction(()=>!document.querySelector('#loadCountries').disabled);
    assert.equal(await page.locator('#countries .catalog-row').count(),0,'late Hero response must not appear under OTPGmail');
    await page.getByRole('button',{name:'保存选择',exact:true}).click();
    const saved=calls.find(c=>c.body?.profile);assert.deepEqual(saved.body.profile.phoneCountries.map(c=>c.iso),['PT','US']);
    assert.equal(saved.body.profile.registration.captcha_solver,'yes');
    await page.getByRole('link',{name:'代理池',exact:true}).click();
    await page.locator('#proxyChoice').selectOption('node-'+'a'.repeat(64));
    await page.getByRole('button',{name:'用于后续任务',exact:true}).click();
    await page.getByRole('button',{name:'检测当前选择',exact:true}).click();
    await page.waitForFunction(()=>location.hash==='#tasks');
    assert.ok(calls.some(c=>c.body?.kind==='proxy_check'&&c.body.count===1));
    assert.ok(calls.some(c=>c.body?.profile?.proxy?.nodeId==='node-'+'a'.repeat(64)));
    await page.getByRole('link',{name:'账户管理',exact:true}).click();
    await page.locator('#accountRows').getByRole('button',{name:'详情',exact:true}).click();
    await page.locator('#accountDetails').getByText('合成设备 · Mac · 此工作台',{exact:true}).waitFor();
    assert.ok((await page.locator('#accountDetails').textContent()).includes('synthetic-order · 1234 VND'));
    await page.getByRole('button',{name:'查询订阅',exact:true}).click();
    await page.locator('#accountDetails').getByText(/有有效订阅 · 自动续费未开/).waitFor();
    await page.locator('#accountDialog').getByRole('button',{name:'关闭',exact:true}).click();
    const out=path.resolve(__dirname,'../../.cache/workbench-review');fs.mkdirSync(out,{recursive:true});
    await page.screenshot({path:path.join(out,'desktop.png'),fullPage:true});
    await page.setViewportSize({width:390,height:844});
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
    await page.screenshot({path:path.join(out,'mobile.png'),fullPage:true});
    failRate=true;
    await page.reload();await page.locator('#accountRows').getByText('sample@example.test',{exact:true}).waitFor();
    await page.getByRole('link',{name:'创建管理',exact:true}).click();
    await page.getByRole('button',{name:'供应商与资源',exact:true}).click();
    await page.getByRole('button',{name:'查询仓库',exact:true}).click();
    await page.getByText('1234 VND',{exact:true}).waitFor();
    assert.match(await page.locator('#resourceRate').textContent(),/汇率暂不可用/);
    assert.deepEqual(errors,[]);
  }finally{await browser.close();await new Promise(resolve=>server.close(resolve));}
});
