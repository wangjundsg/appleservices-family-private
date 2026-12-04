'use strict';
// Official catalog/receipt adapters. Scheduling and paid-request intent live in SQLite.
const {loadKey, inspect} = require('./otpgmail.cjs');
const fail = code => Object.assign(new Error(code), {code});
const positive = value => Number.isFinite(Number(value)) && Number(value) > 0;
const safeID = value => typeof value === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(value);

function countryIndex() {
  const names = new Intl.DisplayNames(['en'], {type:'region'}), result = new Map();
  for (let a=65; a<=90; a++) for (let b=65; b<=90; b++) {
    const iso = String.fromCharCode(a,b), name = names.of(iso);
    if (name && name !== iso) result.set(name.toLowerCase(), iso);
  }
  for (const [name,iso] of Object.entries({usa:'US',england:'GB',uk:'GB','united states of america':'US',
    'south korea':'KR','north korea':'KP',russia:'RU',vietnam:'VN','czech republic':'CZ',
    'hong kong':'HK',macau:'MO',taiwan:'TW',laos:'LA',bolivia:'BO',venezuela:'VE',
    tanzania:'TZ','ivory coast':'CI','cape verde':'CV','congo (dem. rep.)':'CD'})) result.set(name,iso);
  return result;
}

class Providers {
  constructor(settings, {fetchImpl=fetch, keyLoader=loadKey, timeoutMs=180000}={}) {
    this.settings=settings; this.fetch=fetchImpl; this.keyLoader=keyLoader;
    this.mailKey=null;
    this.deadline=Date.now()+Math.max(1,Math.min(180000,timeoutMs));
  }
  key(provider) {
    if (provider==='otpgmail') return this.mailKey ||= this.settings.otpGmailKey || this.keyLoader(this.settings.credentialFile);
    const key = this.settings.heroKey || process.env.SMS_API_KEY_HERO || process.env.HERO_API_KEY;
    if (!key) throw fail('hero_key_missing');
    return key;
  }
  async request(url, options={}) {
    const {timeoutMs=20000,...requestOptions}=options;
    let response;
    const remaining=Math.max(1,Math.ceil(Math.min(timeoutMs,this.deadline-Date.now())));
    try {response=await this.fetch(url,{redirect:'error',signal:AbortSignal.timeout(remaining),...requestOptions});}
    catch {throw fail('provider_transport_unknown');}
    let text;
    try {text=await response.text();} catch {throw fail('provider_transport_unknown');}
    if (response.status===429) throw fail('provider_rate_limited');
    if (response.status===401 || response.status===403) throw fail('provider_auth_required');
    return {response,text};
  }
  async otp(route, {body, intent}={}) {
    if (!/^(phone\/(config|services(?:\/[A-Za-z0-9_-]+\/countries(?:\/[A-Z-]+\/providers)?)?|orders(?:\/[A-Za-z0-9_-]+(?:\/(next|finish|cancel))?)?)|orders(?:\/[A-Za-z0-9_-]+(?:\/next-code)?)?)$/.test(route)) throw fail('provider_route_invalid');
    const {response,text}=await this.request('https://otpgmail.net/v1/'+route,{
      timeoutMs:body===undefined?20000:60000,
      method:body===undefined?'GET':'POST', headers:{Authorization:'Bearer '+this.key('otpgmail'),
        'Content-Type':'application/json','X-Lang':'en',...(intent?{'Idempotency-Key':intent}:{})},
      ...(body===undefined?{}:{body:JSON.stringify(body)})});
    let value; try {value=JSON.parse(text);} catch {throw fail('provider_response_invalid');}
    if (!response.ok || value?.success!==true) {
      const code=value?.error?.code;
      const allowed=['OUT_OF_STOCK','PHONE_PRICE_CHANGED','PHONE_PROVIDER_UNAVAILABLE','PHONE_COUNTRY_UNAVAILABLE',
        'INSUFFICIENT_BALANCE','PHONE_DISABLED','PHONE_OPEN_LIMIT','PHONE_ACTION_NOT_ALLOWED'];
      const error=fail(allowed.includes(code)?code:'provider_result_unknown');
      error.refunded=value?.error?.details?.refunded===true;
      throw error;
    }
    return value.data;
  }
  async hero(action, parameters={}) {
    const query=new URLSearchParams({api_key:this.key('hero'),action,...parameters});
    const {response,text}=await this.request('https://hero-sms.com/stubs/handler_api.php?'+query);
    if (!response.ok) throw fail('provider_result_unknown');
    try {return JSON.parse(text);} catch {return text.trim();}
  }
  async countries(provider) {
    if (provider==='otpgmail') {
      const services=await this.otp('phone/services');
      const apple=services?.items?.find(s=>/apple/i.test(s.name) && safeID(s.code));
      if (!apple) throw fail('apple_phone_service_unavailable');
      const catalog=await this.otp('phone/services/'+apple.code+'/countries');
      if (!Array.isArray(catalog?.countries)) throw fail('provider_response_invalid');
      return catalog.countries.map(c=>({provider,service:apple.code,id:c.iso,iso:c.iso,name:c.name,
        price:c.priceVnd,currency:'VND',stock:c.stock,lowStock:c.lowStock===true}));
    }
    if (provider!=='hero') throw fail('provider_not_supported');
    const catalog=await this.hero('getCountries'), prices=await this.hero('getPrices',{service:'wx'});
    const countries=Array.isArray(catalog)?catalog:
      catalog && typeof catalog==='object'?Object.values(catalog):null;
    const index=countryIndex();
    if (!countries || countries.some(c=>!c || !safeID(String(c.id)) || typeof c.eng!=='string') ||
        !prices || typeof prices!=='object' || Array.isArray(prices)) throw fail('provider_response_invalid');
    return countries.filter(c=>Number(c.visible)===1).map(c=>{
      const quote=prices[String(c.id)]?.wx;
      return {provider,service:'wx',id:String(c.id),iso:index.get(String(c.eng).toLowerCase()) || null,
        name:c.chn || c.eng,price:quote?.cost ?? null,currency:'USD',stock:quote?.count || 0};
    });
  }
  async phoneOffers(provider, service, country) {
    if (!safeID(service) || !safeID(country)) throw fail('provider_selection_invalid');
    if (provider==='otpgmail') {
      const catalog=await this.otp(`phone/services/${service}/countries/${country}/providers`);
      if (!Array.isArray(catalog?.providers)) throw fail('provider_response_invalid');
      return catalog.providers.filter(p=>positive(p.priceVnd) && (p.stock>0 || p.lowStock===true)).map(p=>({
        provider,service,country,key:p.key,price:p.priceVnd,currency:'VND',stock:p.stock,lowStock:p.lowStock===true,
      })).sort((a,b)=>a.price-b.price);
    }
    if (provider!=='hero') throw fail('provider_not_supported');
    const {response,text}=await this.request('https://hero-sms.com/api/v1/activations/offers/sms?'+new URLSearchParams({services:service,countries:country}),{
      headers:{Authorization:'ApiKey '+this.key('hero'),Accept:'application/json'}});
    let value; try {value=JSON.parse(text);} catch {throw fail('provider_response_invalid');}
    if (!response.ok) throw fail('provider_result_unknown');
    const prices=value?.data?.[service]?.[country]?.map;
    if (!prices || typeof prices!=='object') return [];
    return Object.entries(prices).filter(([price,stock])=>positive(price) && Number.isInteger(stock) && stock>0)
      .map(([price,stock])=>({provider,service,country,price:Number(price),currency:'USD',stock})).sort((a,b)=>a.price-b.price);
  }
  async buyPhone(offer, intent) {
    if (!safeID(intent) || !safeID(offer.service) || !safeID(offer.country) || !positive(offer.price)) throw fail('provider_selection_invalid');
    if (offer.provider==='otpgmail') {
      if (!Number.isSafeInteger(offer.price) || !safeID(offer.key)) throw fail('provider_selection_invalid');
      return this.otp('phone/orders',{intent,body:{service:offer.service,country:offer.country,provider:offer.key,
        quantity:1,maxPriceVnd:offer.price,wait:false}});
    }
    if (offer.provider!=='hero') throw fail('provider_not_supported');
    const order=await this.hero('getNumberV2',{service:offer.service,country:offer.country,maxPrice:offer.price,fixedPrice:'true'});
    if (order==='NO_NUMBERS') throw fail('OUT_OF_STOCK');
    if (order==='NO_BALANCE') throw fail('INSUFFICIENT_BALANCE');
    if (!order || typeof order!=='object' || !order.activationId) throw fail('provider_result_unknown');
    return order;
  }
  async readPhone(provider,id) {
    if (!safeID(String(id))) throw fail('provider_order_invalid');
    if (provider==='otpgmail') return this.otp('phone/orders/'+id);
    if (provider==='hero') return this.hero('getStatusV2',{id});
    throw fail('provider_not_supported');
  }
  async smsAction(id, action, status) {
    if (!safeID(String(id))) throw fail('provider_order_invalid');
    const order=await this.otp('phone/orders/'+id);
    if (order.id!==String(id)) throw fail('provider_order_mismatch');
    if (order.expiresAt && order.expiresAt<=Date.now()/1000) throw fail('phone_order_expired');
    if (action==='getStatus') {
      if (['cancelled','expired','failed','completed'].includes(order.status)) return 'STATUS_CANCEL';
      if (order.status==='received' && /^\d{6}$/.test(order.code || '') && !order.waitingNextCode) return 'STATUS_OK:'+order.code;
      if (['waiting','received'].includes(order.status)) return 'STATUS_WAIT_CODE';
      throw fail('phone_order_not_ready');
    }
    if (action!=='setStatus') throw fail('provider_action_invalid');
    if (status==='3' && order.canRequestNextCode===true) {
      await this.otp('phone/orders/'+id+'/next',{body:{}});return 'ACCESS_RETRY_GET';
    }
    if (status==='8' && order.canCancel===true) {
      const cancelled=await this.otp('phone/orders/'+id+'/cancel',{body:{}});
      if (cancelled.status==='cancelled') return 'ACCESS_CANCEL';
    }
    throw fail('phone_action_requires_readback');
  }
  async mailboxOffers() {
    return inspect({credentialFile:this.settings.credentialFile,fetchImpl:this.fetch,keyLoader:()=>this.key('otpgmail')});
  }
  async displayRate() {
    const source='https://otpgmail.net/api/rate';
    const {response,text}=await this.request(source,{timeoutMs:8000,headers:{Accept:'application/json'}});
    let value;try{value=JSON.parse(text);}catch{throw fail('display_rate_unavailable');}
    const {vndPerUsd,updatedAt}=value?.data || {};
    if(!response.ok || value?.success!==true || !Number.isFinite(vndPerUsd) || vndPerUsd<=0 ||
       !Number.isSafeInteger(updatedAt) || updatedAt>Date.now()/1000+300 || Date.now()/1000-updatedAt>48*3600)
      throw fail('display_rate_unavailable');
    return {vndPerUsd,updatedAt,source};
  }
  async displayCatalog() {
    const requests = await Promise.allSettled([
      this.countries('hero'), this.countries('otpgmail'), this.mailboxOffers(), this.displayRate()
    ]);
    const [hero, otp, mail, rateResult] = requests;
    const rate = rateResult.status === 'fulfilled' ? rateResult.value : null;
    const names = new Intl.DisplayNames(['zh-CN'], {type:'region'});
    const quote = (price, currency) => ({originalPrice:positive(price)?Number(price):null, originalCurrency:currency,
      priceUsd:positive(price)?currency==='USD'?Number(price):currency==='VND'&&rate?Number(price)/rate.vndPerUsd:null:null,
      priceSource:currency==='USD'?'provider_quote':rate?'converted_provider_quote':'exchange_rate_unavailable'});
    const countries = [hero, otp].flatMap(result => result.status === 'fulfilled' ? result.value : [])
      .map(row => ({...row, name: /^[A-Z]{2}$/.test(row.iso || '') ? names.of(row.iso) : row.name,
        ...quote(row.price,row.currency)}));
    const mailboxes = mail.status === 'fulfilled' ? (mail.value.offers || []).map(row => ({...row,
      ...quote(row.priceVnd,'VND')})) : [];
    const labels = ['hero','otpgmail','mailboxes','exchangeRate'];
    const errors = requests.flatMap((result,index) => result.status === 'rejected' ? [{source:labels[index],
      reason:/^[a-zA-Z_0-9]{1,100}$/.test(result.reason?.code || '')?result.reason.code:'catalog_unavailable'}] : []);
    return {countries,mailboxes,exchangeRate:rate,errors,checkedAt:Math.floor(Date.now()/1000)};
  }
  async buyMailbox(warehouse,intent) {
    if (!Number.isSafeInteger(warehouse) || warehouse<1 || !safeID(intent)) throw fail('provider_selection_invalid');
    return this.otp('orders',{intent,body:{service:'wx',domain:'gmail.com',warehouse,quantity:1}});
  }
}

async function dispatch(input, options) {
  const provider=new Providers(input.settings || {},{timeoutMs:input.timeoutMs,...options});
  switch(input.action) {
    case 'countries':return provider.countries(input.provider);
    case 'phoneOffers':return provider.phoneOffers(input.provider,input.service,input.country);
    case 'buyPhone':return provider.buyPhone(input.offer,input.intent);
    case 'readPhone':return provider.readPhone(input.provider,input.id);
    case 'smsAction':return provider.smsAction(input.id,input.smsAction,String(input.status || ''));
    case 'credentials':return {key:provider.key(input.provider)};
    case 'mailboxOffers':return provider.mailboxOffers();
    case 'displayRate':return provider.displayRate();
    case 'displayCatalog':return provider.displayCatalog();
    case 'buyMailbox':return provider.buyMailbox(input.warehouse,input.intent);
    case 'readMailbox':return provider.otp('orders/'+input.id);
    case 'nextMailboxCode':return provider.otp('orders/'+input.id+'/next-code',{body:{confirmFee:false}});
    default:throw fail('provider_action_invalid');
  }
}
if (require.main===module) {
  let input=''; process.stdin.setEncoding('utf8');process.stdin.on('data',chunk=>{input+=chunk;});
  process.stdin.on('end',()=>Promise.resolve().then(()=>dispatch(JSON.parse(input))).then(
    data=>process.stdout.write(JSON.stringify({ok:true,data})),
    error=>{process.stdout.write(JSON.stringify({ok:false,code:error.code || 'provider_result_unknown',refunded:error.refunded===true}));process.exitCode=1;}));
}
module.exports={Providers,dispatch,countryIndex};
