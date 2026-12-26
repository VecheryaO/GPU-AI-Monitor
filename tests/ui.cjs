/* Run against the isolated QA service; never changes production settings. */
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const {chromium}=require(process.argv[2]);
const base=process.argv[3]||'http://127.0.0.1:8791';
const output=path.resolve(__dirname,'../qa-ui');fs.mkdirSync(output,{recursive:true});
(async()=>{
 const browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
 const context=await browser.newContext({viewport:{width:1280,height:850},colorScheme:'dark'});
 const page=await context.newPage();let errors=[];page.on('pageerror',e=>errors.push(e.message));
 const original=await (await context.request.get(base+'/api/settings')).json();delete original.version;
 let checks=[];
 try{
  await page.goto(base);await page.locator('#metrics .metric').first().waitFor();
  assert.equal(await page.locator('#metrics .metric').count(),4);checks.push('real GPU metrics');
  assert.ok(await page.locator('#queue .queue-row').count()<=3);checks.push('compact queue');
  await page.screenshot({path:path.join(output,'overview-dark.png'),fullPage:true});
  await page.getByRole('button',{name:'История задач',exact:true}).click();await page.locator('#jobTable table').waitFor();
  await page.locator('#jobTable [data-detail]').first().click();await page.locator('dialog').waitFor({state:'visible'});
  assert.ok(await page.locator('#jobDetail').innerText());await page.screenshot({path:path.join(output,'task-detail.png')});
  await page.getByRole('button',{name:'Закрыть',exact:true}).click();
  await page.locator('#jobSearch').fill('NO_SUCH_MODEL_123456');await page.waitForTimeout(600);
  await page.getByText('Задания по выбранным условиям не найдены.').waitFor();checks.push('history search and details');
  await page.locator('#jobSearch').fill('');await page.waitForTimeout(500);
  await page.getByRole('button',{name:'Настройки',exact:true}).click();
  await page.locator('[name=theme]').selectOption('light');await page.locator('[name=tariff]').fill('0');
  await page.getByRole('button',{name:'Сохранить настройки'}).click();await page.getByText('Настройки сохранены').waitFor();
  assert.equal(await page.locator('html').getAttribute('data-theme'),'light');
  assert.equal((await (await context.request.get(base+'/api/settings')).json()).tariff,0);checks.push('settings persist; zero tariff; light theme');
  await page.screenshot({path:path.join(output,'settings-light.png'),fullPage:true});
  await page.getByRole('button',{name:'Энергия',exact:true}).click();await page.locator('#energyMetrics .metric').first().waitFor();
  await page.screenshot({path:path.join(output,'energy-light.png')});checks.push('energy view');
  await page.getByRole('button',{name:'События',exact:true}).click();await page.screenshot({path:path.join(output,'events-light.png')});
  await page.getByRole('button',{name:'Обзор',exact:true}).click();
  for(const [width,height] of [[1280,850],[740,478],[540,700]]){
   await page.setViewportSize({width,height});await page.waitForTimeout(200);
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,`horizontal overflow at ${width}`);
   if(width===740){let first=await page.locator('#queue .queue-row').first().boundingBox();if(first)assert.ok(first.y+first.height<height,'first task fits compact viewport');}
   await page.screenshot({path:path.join(output,`overview-${width}.png`)});
  }
  checks.push('responsive 1280 / 740 / 540, first task visible');
  assert.deepEqual(errors,[]);checks.push('no JavaScript exceptions');
  fs.writeFileSync(path.join(output,'results.json'),JSON.stringify({passed:checks,errors},null,2));console.log(JSON.stringify({passed:checks,errors},null,2));
 }finally{
  await context.request.post(base+'/api/settings',{headers:{'X-GPU-Monitor':'1'},data:original});await browser.close();
 }
})().catch(e=>{console.error(e);process.exitCode=1;});
