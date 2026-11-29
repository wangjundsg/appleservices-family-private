'use strict';
const {test}=require('node:test'), assert=require('node:assert/strict');
const {Providers,countryIndex}=require('./workbench-providers.cjs');
const reply=(data,status=200)=>({ok:status===200,status,text:async()=>JSON.stringify(data)});
const otp=data=>reply({success:true,data});

test('mailbox next code never authorizes a fee or rents another inbox',async()=>{
  const {dispatch}=require('./workbench-providers.cjs');
  let count=0;
  await dispatch({settings:{otpGmailKey:'fixture'},action:'nextMailboxCode',id:'original-order'}, {fetchImpl:async(url,options)=>{
    count++;assert.equal(url,'https://otpgmail.net/v1/orders/original-order/next-code');
    assert.equal(options.method,'POST');assert.deepEqual(JSON.parse(options.body),{confirmFee:false});
    return otp({listening:true});
  }});
  assert.equal(count,1);
});

test('display rate uses the official public reference without provider credentials',async()=>{
  const updatedAt=Math.floor(Date.now()/1000);
  const adapter=new Providers({},{fetchImpl:async(url,options)=>{
    assert.equal(url,'https://otpgmail.net/api/rate');
    assert.equal(options.headers.Authorization,undefined);
    return otp({vndPerUsd:26310,updatedAt});
  }});
  assert.deepEqual(await adapter.displayRate(),{vndPerUsd:26310,updatedAt,source:'https://otpgmail.net/api/rate'});
  for(const value of [{vndPerUsd:0,updatedAt},{vndPerUsd:26310,updatedAt:1}]){
    const invalid=new Providers({},{fetchImpl:async()=>otp(value)});
    await assert.rejects(()=>invalid.displayRate(),e=>e.code==='display_rate_unavailable');
  }
});

test('country names map beyond the former country whitelist',()=>{
  const index=countryIndex();
  assert.equal(index.get('argentina'),'AR');assert.equal(index.get('usa'),'US');
  assert.equal(index.get('new zealand'),'NZ');
});
test('Hero country catalog accepts ID-keyed responses as well as arrays',async()=>{
  const countries=[{id:187,eng:'USA',chn:'美国',visible:1},{id:117,eng:'Portugal',visible:1}];
  for(const catalog of [countries,Object.fromEntries(countries.map(c=>[c.id,c]))]){
    const adapter=new Providers({heroKey:'fixture-key'},{fetchImpl:async url=>
      new URL(url).searchParams.get('action')==='getCountries'?reply(catalog):reply({'187':{wx:{cost:0.12,count:7}}})});
    const result=await adapter.countries('hero');
    assert.equal(result.find(c=>c.id==='187').price,0.12);
    assert.equal(result.find(c=>c.id==='187').stock,7);
    assert.equal(result.find(c=>c.id==='187').iso,'US');
    assert.equal(result.find(c=>c.id==='117').price,null);
  }
});
test('OTPGmail phone service is resolved from phone catalog, not inbox service',async()=>{
  const paths=[];
  const adapter=new Providers({credentialFile:'fixture'},{keyLoader:()=> 'fixture-key',fetchImpl:async url=>{
    paths.push(url);
    return url.endsWith('/services')?otp({items:[{code:'apple-phone',name:'Apple'}]}):
      otp({countries:[{iso:'AR',name:'Argentina',priceVnd:100,stock:9}]});
  }});
  const result=await adapter.countries('otpgmail');
  assert.equal(result[0].service,'apple-phone');
  assert.match(paths[1],/apple-phone\/countries$/);
});
test('phone offers sort only the requested country by price',async()=>{
  const adapter=new Providers({},{keyLoader:()=> 'fixture-key',fetchImpl:async()=>otp({providers:[
    {key:'high',priceVnd:500,stock:20},{key:'low',priceVnd:100,stock:1},
    {key:'empty',priceVnd:50,stock:0},{key:'limited',priceVnd:200,stock:0,lowStock:true}]})});
  const result=await adapter.phoneOffers('otpgmail','apple','AR');
  assert.deepEqual(result.map(o=>o.key),['low','limited','high']);
  assert.ok(result.every(o=>o.country==='AR'));
});
test('Hero uses documented price map and exact quoted price purchase',async()=>{
  const calls=[];
  const adapter=new Providers({heroKey:'fixture-key'},{fetchImpl:async(url,options)=>{
    calls.push({url,options});
    return url.includes('/offers/')?reply({data:{wx:{'999':{map:{'0.08':4,'0.02':2,'0.01':0}}}}}):
      reply({activationId:'fixture-order'});
  }});
  const offers=await adapter.phoneOffers('hero','wx','999');
  assert.deepEqual(offers.map(o=>o.price),[0.02,0.08]);
  assert.equal(calls[0].options.headers.Authorization,'ApiKey fixture-key');
  await adapter.buyPhone(offers[0],'fixture-intent');
  const query=new URL(calls[1].url).searchParams;
  assert.equal(query.get('fixedPrice'),'true');assert.equal(query.get('maxPrice'),'0.02');
  assert.equal(query.get('country'),'999');
});
test('OTPGmail preserves idempotency key, waits false, and pending receipt',async()=>{
  let options;
  const adapter=new Providers({},{keyLoader:()=> 'fixture-key',fetchImpl:async(_url,o)=>{
    options=o;return otp({id:'original-order',status:'pending',seekUntil:123});
  }});
  const result=await adapter.buyPhone({provider:'otpgmail',service:'apple',country:'AR',key:'tier',price:200},'fixed-intent');
  assert.equal(options.headers['Idempotency-Key'],'fixed-intent');
  assert.deepEqual(JSON.parse(options.body),{service:'apple',country:'AR',provider:'tier',quantity:1,maxPriceVnd:200,wait:false});
  assert.equal(result.status,'pending');
});
test('unknown paid result is not retried by adapter and errors do not expose secrets',async()=>{
  let calls=0;
  const adapter=new Providers({},{keyLoader:()=> 'fixture-key',fetchImpl:async()=>{
    calls++;throw new Error('upstream secret response');
  }});
  await assert.rejects(()=>adapter.buyPhone({provider:'otpgmail',service:'apple',country:'AR',key:'tier',price:200},'intent'),
    e=>e.code==='provider_transport_unknown' && !e.message.includes('secret'));
  assert.equal(calls,1);
});
test('read existing OTPGmail order only makes GET',async()=>{
  let request;
  const adapter=new Providers({},{keyLoader:()=> 'fixture-key',fetchImpl:async(url,options)=>{
    request={url,options};return otp({id:'original-order',status:'waiting'});
  }});
  await adapter.readPhone('otpgmail','original-order');
  assert.equal(request.options.method,'GET');assert.match(request.url,/orders\/original-order$/);
});
test('OTPGmail SMS bridge reads fresh code and never implicitly asks for next',async()=>{
  const methods=[];
  const adapter=new Providers({otpGmailKey:'fixture-key'},{fetchImpl:async(_url,options)=>{
    methods.push(options.method);return otp({id:'phone-order',status:'received',code:'123456',expiresAt:Date.now()/1000+60,waitingNextCode:false});
  }});
  assert.equal(await adapter.smsAction('phone-order','getStatus'),'STATUS_OK:123456');
  assert.deepEqual(methods,['GET']);
});
test('OTPGmail SMS bridge refuses expired code and unsupported next-code write',async()=>{
  let methods=[];
  const adapter=new Providers({otpGmailKey:'fixture-key'},{fetchImpl:async(_url,options)=>{
    methods.push(options.method);return otp({id:'phone-order',status:'received',code:'123456',expiresAt:1});
  }});
  await assert.rejects(()=>adapter.smsAction('phone-order','getStatus'),e=>e.code==='phone_order_expired');
  const unsupported=new Providers({otpGmailKey:'fixture-key'},{fetchImpl:async(_url,options)=>{
    methods.push(options.method);return otp({id:'phone-order',status:'received',canRequestNextCode:false});
  }});
  await assert.rejects(()=>unsupported.smsAction('phone-order','setStatus','3'),e=>e.code==='phone_action_requires_readback');
  assert.deepEqual(methods,['GET','GET']);
});
