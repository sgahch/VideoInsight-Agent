'use strict';
// 供 node:test 使用的最小假 DOM：仅覆盖 reader 与 evidence 模块用到的表面。
// 不是浏览器仿真——元素位置/尺寸由测试显式设置。

function selectorParts(selector) {
  const out = { tag: null, classes: [], attr: null };
  for (const piece of String(selector).split(/(?=[.#\[])/)) {
    if (!piece) continue;
    if (piece.startsWith('.')) out.classes.push(piece.slice(1));
    else if (piece.startsWith('[')) {
      const m = piece.match(/^\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]$/);
      if (m) out.attr = { name: m[1], value: m[2] ?? null };
    } else out.tag = piece.toUpperCase();
  }
  return out;
}

function matches(element, selector) {
  const p = selectorParts(selector);
  if (p.tag && element.tagName !== p.tag) return false;
  if (p.classes.some((c) => !element.classList?.contains(c))) return false;
  if (p.attr) {
    const camel = p.attr.name.replace(/^data-/, '').replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    const value = element.dataset?.[camel] ?? element.dataset?.[p.attr.name] ?? element.getAttribute?.(p.attr.name);
    if (p.attr.value === null ? value === undefined || value === null : value !== p.attr.value) return false;
  }
  return true;
}

class FakeClassList {
  constructor() { this.set = new Set(); }
  add(...names) { names.forEach((n) => this.set.add(n)); }
  remove(...names) { names.forEach((n) => this.set.delete(n)); }
  toggle(name, force) {
    const on = force === undefined ? !this.set.has(name) : Boolean(force);
    on ? this.set.add(name) : this.set.delete(name);
    return on;
  }
  contains(name) { return this.set.has(name); }
}

class FakeElement {
  constructor(tag, doc) {
    this.tagName = String(tag).toUpperCase();
    this.doc = doc;
    this.id = null;
    this.children = [];
    this.parentElement = null;
    this.dataset = {};
    this.style = {};
    this.attributes = {};
    this.listeners = {};
    this.classList = new FakeClassList();
    this.hidden = false;
    this.disabled = false;
    this.offsetHeight = 40;
    this.offsetTop = 0;
    this.clientHeight = 600;
    this.scrollTop = 0;
    this._text = '';
    this.scrolledIntoView = 0;
    this.value = '';
  }
  append(...nodes) { for (const n of nodes) { this.children.push(n); n.parentElement = this; } }
  appendChild(node) { this.append(node); return node; }
  prepend(...nodes) { for (const n of [...nodes].reverse()) { this.children.unshift(n); n.parentElement = this; } }
  remove() {
    if (this.parentElement) {
      this.parentElement.children = this.parentElement.children.filter((c) => c !== this);
      this.parentElement = null;
    }
  }
  replaceWith(...nodes) {
    if (!this.parentElement) return;
    const i = this.parentElement.children.indexOf(this);
    if (i >= 0) {
      this.parentElement.children.splice(i, 1, ...nodes);
      nodes.forEach((n) => { n.parentElement = this.parentElement; });
    }
    this.parentElement = null;
  }
  get className() { return [...this.classList.set].join(' '); }
  set className(value) { this.classList.set = new Set(String(value).split(/\s+/).filter(Boolean)); }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() {
    return this.children.length
      ? this.children.map((c) => c.textContent).join('')
      : this._text;
  }
  set innerHTML(value) { this._text = String(value); this.children = []; }
  get innerHTML() { return this._text; }
  get childNodes() { return this.children; }
  get firstElementChild() { return this.children[0] || null; }
  getAttribute(name) { return this.attributes[name] ?? null; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  removeEventListener(type, fn) {
    const list = this.listeners[type];
    if (list) this.listeners[type] = list.filter((f) => f !== fn);
  }
  dispatchEvent(type, extra = {}) {
    const event = Object.assign({ type, target: this, currentTarget: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } }, extra);
    for (const fn of [...(this.listeners[type] || [])]) fn(event);
    return !event.defaultPrevented;
  }
  scrollIntoView() { this.scrolledIntoView += 1; }
  getBoundingClientRect() {
    let top = this.offsetTop;
    for (let p = this.parentElement; p && p.getBoundingClientRect; p = p.parentElement) top += p.offsetTop;
    return { top, height: this.offsetHeight, bottom: top + this.offsetHeight };
  }
  focus() { this.doc.activeElement = this; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  closest(selector) {
    let el = this;
    while (el && el.matches) {
      if (el.matches(selector)) return el;
      el = el.parentElement;
    }
    return null;
  }
  matches(selector) { return matches(this, selector); }
  querySelectorAll(selector) {
    const out = [];
    const walk = (el) => {
      for (const child of el.children) {
        if (child.nodeType !== 3 && matches(child, selector)) out.push(child);
        if (child.nodeType !== 3) walk(child);
      }
    };
    walk(this);
    return out;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

class FakeWindow {
  constructor() { this.scrollY = 0; this.innerHeight = 600; this.listeners = {}; }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  removeEventListener(type, fn) {
    const list = this.listeners[type];
    if (list) this.listeners[type] = list.filter((f) => f !== fn);
  }
  scroll(top) {
    this.scrollY = top;
    for (const fn of [...(this.listeners.scroll || [])]) fn({ type: 'scroll', target: this });
  }
}

function makeDocument() {
  const elements = new Set();
  const doc = {
    activeElement: null,
    body: null,
    createElement(tag) { const el = new FakeElement(tag, doc); elements.add(el); return el; },
    getElementById(id) {
      for (const el of elements) if (el.id === id) return el;
      return null;
    },
    querySelector(selector) {
      for (const el of elements) if (matches(el, selector)) return el;
      return null;
    },
    createTextNode(data) {
      return {
        nodeType: 3,
        data: String(data),
        get textContent() { return this.data; },
        parentElement: null,
        replaceWith(...nodes) {
          if (!this.parentElement) return;
          const i = this.parentElement.children.indexOf(this);
          if (i >= 0) {
            this.parentElement.children.splice(i, 1, ...nodes);
            nodes.forEach((n) => { n.parentElement = this.parentElement; });
          }
          this.parentElement = null;
        },
      };
    },
    createDocumentFragment() { const f = new FakeElement('#document-fragment', doc); return f; },
    // SHOW_TEXT = 4；只收集元素后代里的文本节点，按文档顺序。
    createTreeWalker(root, whatToShow) {
      const nodes = [];
      const walk = (el) => {
        for (const child of el.children) {
          if (child.nodeType === 3) nodes.push(child);
          else walk(child);
        }
      };
      walk(root);
      let i = -1;
      return { currentNode: null, nextNode() { i += 1; this.currentNode = nodes[i] || null; return this.currentNode; } };
    },
  };
  doc.body = new FakeElement('body', doc);
  return doc;
}

module.exports = { FakeElement, FakeWindow, makeDocument, selectorParts, matches };
