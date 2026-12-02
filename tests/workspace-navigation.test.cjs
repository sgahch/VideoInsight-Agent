const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function workspace(hash = '', pathname = '/') {
  const nodes = new Map();
  function node(id) {
    if (!nodes.has(id)) nodes.set(id, {id, attributes:{}, listeners:{}, textContent:'', value:'',
      classList:{contains:()=>false,toggle(){}},
      setAttribute(key,value){this.attributes[key]=value;},
      removeAttribute(key){delete this.attributes[key];},
      getAttribute(key){return this.attributes[key];},
      addEventListener(type,listener){this.listeners[type]=listener;},
      append(){},prepend(){},closest(){return this;}
    });
    return nodes.get(id);
  }
  const home=node('queueHomeLink'); home.attributes.href='/';
  const settings=node('settingsLink'); settings.attributes.href='#settings';
  const cookies=node('cookiesLink'); cookies.attributes.href='/#cookies';
  const agent=node('agentLink'); agent.attributes.href='#agent';
  const tabs=['summaryOutput','transcriptOutput','commentsOutput','rawOutput'].map(id=>{
    const tab=node('tab-'+id); tab.dataset={target:id}; return tab;
  });
  const listeners={};
  const location={pathname,hash};
  const document={body:{dataset:{view:'queue'}},createElement:()=>node('new-'+nodes.size),
    querySelector:()=>node('main'),getElementById:node,
    querySelectorAll:selector=>selector==='.tab-btn'?tabs:[home,settings,cookies,agent],
    addEventListener(type,listener){listeners[type]=listener;}
  };
  const context={document,location,history:{pushState(state,title,path){const url=new URL(path,'https://example.test'); location.pathname=url.pathname; location.hash=url.hash;}},
    Event, addEventListener(type,listener){listeners[type]=listener;},
    dispatchEvent(event){listeners[event.type](event);},scrollTo(){}};
  context.window=context;
  vm.runInNewContext(fs.readFileSync('web/workspace.js','utf8'),context);
  return {document,location,node,click(target){listeners.click({target,preventDefault(){}});},hashchange(value){location.hash=value;listeners.hashchange();}};
}

test('returning home removes settings hash and restores the workspace without losing an import draft',()=>{
  const page=workspace('#settings');
  page.node('videoUrl').value='https://example.test/unsent';
  assert.equal(page.document.body.dataset.panel,'settings');
  page.click(page.node('queueHomeLink'));
  assert.equal(page.location.hash,'');
  assert.equal(page.document.body.dataset.panel,undefined);
  assert.equal(page.node('videoUrl').value,'https://example.test/unsent');
});
test('reading and chat controls update their selected state',()=>{
  const page=workspace();
  page.node('readerChatTab').listeners.click();
  assert.equal(page.document.body.dataset.readerPane,'chat');
  assert.equal(page.node('readerChatTab').attributes['aria-selected'],'true');
  page.node('readerReadingTab').listeners.click();
  assert.equal(page.document.body.dataset.readerPane,'reading');
  assert.equal(page.node('readerChatTab').attributes['aria-selected'],'false');
});
test('hash navigation opens the requested configuration and can return to chat',()=>{
  const page=workspace();
  page.hashchange('#cookies');
  assert.equal(page.document.body.dataset.panel,'cookies');
  page.hashchange('#agent');
  assert.equal(page.document.body.dataset.panel,undefined);
  assert.equal(page.document.body.dataset.readerPane,'chat');
});

test('an authorization link from task detail opens the canonical location without replacing the page',()=>{
  const page=workspace('', '/view/example');
  page.click(page.node('cookiesLink'));
  assert.equal(page.location.pathname,'/');
  assert.equal(page.location.hash,'#cookies');
  assert.equal(page.document.body.dataset.panel,'cookies');
  assert.equal(page.node('cookiesLink').attributes['aria-current'],'page');
});
