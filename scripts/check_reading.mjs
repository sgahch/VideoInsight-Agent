import fs from 'node:fs/promises';
import {fileURLToPath} from 'node:url';
import {checks} from '../tests/reading_browser_checks.mjs';
const root=fileURLToPath(new URL('../',import.meta.url));
const fixture=JSON.parse(await fs.readFile(root+'output/reading-fixture/active.json','utf8'));
const spaces=await listTaskSpaces();
const prior=spaces.find(s=>s.name==='VideoInsight 阅读验收');
const task=!prior?await taskSpace('VideoInsight 阅读验收'):prior.ownership==='user'?await claimTaskSpace(prior.id):await taskSpace(prior.id);
const managed=await task.pages();
const page=managed[0]??await task.adopt((await task.tabs())[0].page);
const passed=[];
try{
 for(const [name,check] of Object.entries(checks)){await check(page,fixture);passed.push(name);console.log('PASS '+name)}
 console.log('READING_CHECKS_OK '+passed.join(','));
 await fs.writeFile(fixture.run_dir+'/browser-checks.json',JSON.stringify({passed,at:new Date().toISOString()},null,2));
}catch(error){console.log(await page.snapshot());throw error}
// Browser finish is deliberately a separate last invocation per Ego runtime guide.
await fs.writeFile(fixture.run_dir+'/browser-space.json',JSON.stringify({space:task.spaceId,page:page.label}));
