// The sign-in form on phones, tablets and desktops. Synthetic server; no account or live host.
const assert=require('node:assert/strict'),fs=require('node:fs'),http=require('node:http'),path=require('node:path');
const {chromium}=require('playwright');
const server=http.createServer((req,res)=>{try{const file=path.join(process.cwd(),'harbour/static',req.url==='/'?'index.html':req.url.replace('/static/',''));res.setHeader('Content-Type',file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':file.endsWith('.svg')?'image/svg+xml':'text/html');res.end(fs.readFileSync(file));}catch{res.statusCode=404;res.end();}});
(async()=>{
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 const browser=await chromium.launch({headless:true,executablePath:process.env.HARBOUR_TEST_BROWSER||(fs.existsSync(chromium.executablePath())?chromium.executablePath():'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')});
 try{
  fs.mkdirSync('test-results',{recursive:true});
  for(const [width,height,touch] of [[300,600,true],[320,568,true],[440,956,true],[551,800,true],[600,960,true],[667,375,true],[956,440,true],[820,1180,true],[1440,900,false]]){
   const context=await browser.newContext({viewport:{width,height},hasTouch:touch,isMobile:touch}),page=await context.newPage(),errors=[];
   page.on('pageerror',error=>errors.push(error.message));
   await page.route('**/api/**',route=>{const request=route.request();return request.url().endsWith('/config')?route.fulfill({json:{demo:false,version:'test'}}):route.fulfill({status:request.method()==='POST'?403:401,json:{detail:request.method()==='POST'?'Origin not allowed':'Please sign in'}});});
   await page.goto('http://127.0.0.1:'+server.address().port);
   await page.locator('#login-form [name=name]').fill('example');await page.locator('#login-form [name=password]').fill('example-long-password');
   await page.locator('#login-form [type=submit]').click();await page.getByText('Origin not allowed',{exact:true}).waitFor();
   const sizes=await page.locator('#login-form input').evaluateAll(inputs=>inputs.map(input=>parseFloat(getComputedStyle(input).fontSize)));
   assert.equal(sizes.length,3);
   // Safari on iOS zooms into fields below 16px and stays zoomed, cutting the form off.
   if(touch)assert(sizes.every(size=>size>=16),`${width}px: ${sizes}`);
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
   assert(await page.locator('#login-form').evaluate(form=>[...form.querySelectorAll('input,button')].every(el=>el.getBoundingClientRect().right<=innerWidth&&el.scrollWidth<=el.clientWidth+1)));
   // An input never reports its placeholder as overflow, so measure the text itself.
   assert.deepEqual(await page.locator('#login-form input').evaluateAll(inputs=>inputs.filter(input=>{const style=getComputedStyle(input),context=document.createElement('canvas').getContext('2d');context.font=`${style.fontSize} ${style.fontFamily}`;return context.measureText(input.placeholder).width>input.clientWidth-parseFloat(style.paddingLeft)-parseFloat(style.paddingRight);}).map(input=>input.placeholder)),[],`${width}px`);
   if(width===440)await page.screenshot({path:'test-results/sign-in-phone.png',fullPage:true});
   assert.deepEqual(errors,[]);await context.close();
  }
  console.log('PASS: sign-in form fits phones, tablets and desktops without triggering zoom');
 }finally{await browser.close();server.close();}
})().catch(error=>{console.error(error);process.exitCode=1;server.close();});
