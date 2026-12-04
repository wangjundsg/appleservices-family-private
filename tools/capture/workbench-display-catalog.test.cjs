const test = require('node:test');
const assert = require('node:assert/strict');
const {Providers} = require('./workbench-providers.cjs');

function fixture() {
  const p = new Providers({});
  p.countries = async provider => [{provider,id:'1',iso:'US',name:'United States',price:provider==='hero'?2:25000,currency:provider==='hero'?'USD':'VND',stock:5}];
  p.mailboxOffers = async () => ({offers:[{warehouse:2,priceVnd:500,stock:7}]});
  p.displayRate = async () => ({vndPerUsd:25000,updatedAt:Math.floor(Date.now()/1000),source:'fixture-rate'});
  return p;
}
test('catalog preserves original quotes and converts VND with an attributed rate',async()=>{
  const result = await fixture().displayCatalog();
  assert.equal(result.countries[0].name,'美国');
  assert.equal(result.countries[0].priceUsd,2);
  assert.equal(result.countries[1].priceUsd,1);
  assert.equal(result.countries[1].originalPrice,25000);
  assert.equal(result.mailboxes[0].priceUsd,.02);
  assert.equal(result.mailboxes[0].stock,7);
  assert.equal(result.exchangeRate.source,'fixture-rate');
});
test('failed exchange rate never relabels VND as dollars and partial providers remain visible',async()=>{
  const p = fixture();
  p.displayRate = async () => {throw Object.assign(new Error(),{code:'display_rate_unavailable'});};
  const result = await p.displayCatalog();
  assert.equal(result.countries[0].priceUsd,2);
  assert.equal(result.countries[1].priceUsd,null);
  assert.equal(result.mailboxes[0].originalCurrency,'VND');
  assert.equal(result.exchangeRate,null);
  assert.deepEqual(result.errors,[{source:'exchangeRate',reason:'display_rate_unavailable'}]);
});
