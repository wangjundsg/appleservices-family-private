'use strict';
const {test}=require('node:test'),assert=require('node:assert/strict');
const {chromium}=require('../../.tools/js/node_modules/playwright-core');
const {generate}=require('./workbench_billing_web.cjs');
test('website adapter clicks once and reads only billing fields',async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const page=await browser.newPage();
  await page.route('https://mockaddress.com/',r=>r.fulfill({contentType:'text/html',body:`
  <input type="checkbox" id="generate-identity-toggle" checked><input type="checkbox" id="generate-card-toggle" checked>
  <button id="generate-address-btn">Generate</button><div id="address-result"></div>
  <script>window.calls=0;document.querySelector('button').onclick=()=>{window.calls++;document.querySelector('#address-result').innerHTML=Object.entries({street:'1 Example Way',city:'Example City',state:'Oregon (OR)',zip:'97001',phone:'+1 (503) 555-0100'}).map(([k,v])=>'<div data-field="'+k+'" data-copy="'+v+'">'+v+'</div>').join('')}</script>`}));
  const p=await generate(page);assert.equal(p.state,'OR');assert.equal(p.phoneNumber,'5550100');assert.equal(p.street1,'1 Example Way');
  assert.deepEqual(await page.evaluate(()=>({calls:window.calls,checked:document.querySelectorAll('input:checked').length})),{calls:1,checked:0});
 }finally{await browser.close();}
});
