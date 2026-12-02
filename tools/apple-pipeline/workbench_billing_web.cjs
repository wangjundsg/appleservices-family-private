'use strict';
const {chromium}=require('../../.tools/js/node_modules/playwright-core');

async function generate(page){
  let limited=false;
  const isLimited=text=>/操作过于频繁|次数已用完|达到.{0,12}上限|rate.?limit|too many requests/i.test(text);
  page.on('dialog',async dialog=>{limited=limited||isLimited(dialog.message());await dialog.dismiss();});
  await page.goto('https://mockaddress.com/',{waitUntil:'domcontentloaded',timeout:20000});
  await page.locator('#generate-identity-toggle').uncheck();
  await page.locator('#generate-card-toggle').uncheck();
  // Use the page's selected state and normal button, including its usage limits.
  await page.locator('#generate-address-btn').click({timeout:5000});
  try{await page.locator('#address-result [data-field="street"][data-copy]').waitFor({timeout:10000});}
  catch(e){
    const text=await page.locator('body').innerText().catch(()=>'');
    if(limited||isLimited(text))throw new Error('billing_source_limited');
    throw e;
  }
  const values=await page.locator('#address-result').evaluate(root=>Object.fromEntries(
    ['street','city','state','zip','phone'].map(k=>[k,root.querySelector(`[data-field="${k}"]`)?.getAttribute('data-copy')])));
  if(Object.values(values).some(v=>typeof v!=='string'||!v.trim()))throw new Error('billing_source_invalid');
  const state=values.state.match(/(?:\(|^)([A-Z]{2})(?:\)|$)/)?.[1];
  let phone=values.phone.replace(/[\s()+.-]/g,'');if(phone.length===11&&phone.startsWith('1'))phone=phone.slice(1);
  return {country:'US',street1:values.street,city:values.city,state,postalCode:values.zip,phoneArea:phone.slice(0,3),phoneNumber:phone.slice(3)};
}

async function main(){
  let input='';for await(const part of process.stdin)input+=part;
  const config=JSON.parse(input), browser=await chromium.launch({channel:'chrome',headless:true});
  const watchdog=setTimeout(()=>browser.close().catch(()=>{}),40000);
  let context,result={};
  try{
    context=await browser.newContext(config.storageState?{storageState:config.storageState}:{});
    const page=await context.newPage();page.setDefaultTimeout(10000);
    result.profile=await generate(page);
  }catch(e){result.error=['billing_source_invalid','billing_source_limited'].includes(e.message)?e.message:'billing_source_unavailable';}
  finally{
    if(context)try{result.storageState=await context.storageState();}catch{}
    clearTimeout(watchdog);await browser.close();
  }
  process.stdout.write(JSON.stringify(result));
}
module.exports={generate};
if(require.main===module)main().catch(()=>{process.stdout.write(JSON.stringify({error:'billing_source_unavailable'}));process.exitCode=1;});
