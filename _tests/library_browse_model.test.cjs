const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '..', 'library.html'), 'utf8');
const source = html.match(/\/\* BEGIN library browsing model[\s\S]*?\*\/([\s\S]*?)\/\* END library browsing model \*\//)[1];
const model = vm.createContext({});
vm.runInContext(source, model);
const plain = value => JSON.parse(JSON.stringify(value));
const work = (id, creator = 'Zebra') => ({id, creator, title: id.split(/[\\/]/).pop()});

test('13,250 works stay in fixed 24-item windows, including clamped and empty pages', () => {
  const works = Array.from({length: 13250}, (_, i) => work(`Zebra/${i}.mp3`));
  assert.equal(model.pageWindow(works, 0).items.length, 24);
  const last = model.pageWindow(works, 10000);
  assert.equal(last.page, 552);
  assert.equal(last.items.length, 2);
  assert.equal(last.items[1].id, 'Zebra/13249.mp3');
  assert.equal(model.pageWindow(works, -1).page, 0);
  assert.equal(model.pageWindow(works, NaN).page, 0);
  assert.deepEqual(plain(model.pageWindow([], 5)), {page: 0, pages: 1, total: 0, start: 0, items: []});
});

test('creator directory preserves complete names and prototype-like names', () => {
  const rows = [work('Zebra/a.mp3'), work('Zebra/b.mp3'), work('__proto__/a.mp3', '__proto__')];
  const creators = model.creatorDirectory(rows);
  assert.equal(creators.size, 2);
  assert.equal(creators.get('Zebra').length, 2);
  assert.equal(creators.get('__proto__')[0], rows[2]);
});

test('folder tree handles both path separators without collapsing identical filenames', () => {
  const rows = [work('Zebra\\Album A\\same.mp3'), work('Zebra/Album B/same.mp3'), work('Zebra/root.mp3')];
  const tree = model.buildCreatorTree(rows, 'Zebra');
  assert.equal(tree.count, 3);
  assert.equal(tree.works[0], rows[2]);
  assert.equal(tree.dirs.get('Album A').works[0], rows[0]);
  assert.equal(tree.dirs.get('Album B').works[0], rows[1]);
  const entries = model.folderEntries(tree);
  assert.deepEqual(plain(entries.map(entry => entry.dir?.name || entry.work.id)), ['Album A', 'Album B', 'Zebra/root.mp3']);
});

test('stale folder paths resolve to nearest surviving ancestor', () => {
  const tree = model.buildCreatorTree([work('Zebra/Album/Part 2/song.mp3')], 'Zebra');
  const found = model.resolveFolder(tree, ['Album', 'Part 1', 'Gone']);
  assert.deepEqual(plain(found.path), ['Album']);
  assert.equal(found.node, tree.dirs.get('Album'));
});

test('remote bookmarks remain works and never manufacture filesystem folders', () => {
  const row = work('remote:youtube:video-id');
  const tree = model.buildCreatorTree([row], 'Zebra');
  assert.equal(tree.dirs.size, 0);
  assert.equal(tree.works[0], row);
});

test('nested directory and direct file results share one 24-item budget', () => {
  const rows = Array.from({length: 40}, (_, i) => work(`Zebra/Folder ${i}/file.mp3`))
    .concat(Array.from({length: 40}, (_, i) => work(`Zebra/direct ${i}.mp3`)));
  const entries = model.folderEntries(model.buildCreatorTree(rows, 'Zebra'));
  assert.equal(entries.length, 80);
  assert.equal(model.pageWindow(entries, 0).items.length, 24);
  assert.equal(model.pageWindow(entries, 1).items.length, 24);
  assert.equal(model.pageWindow(entries, 3).items.length, 8);
});

test('sub:en includes English tracks and intersects repeated subtitle flags', () => {
  const rows = [{subs:['ja']}, {subs:['EN','ja']}, {subs:['en']}, {}];
  const matches = text => {
    const {flags, free} = model.parseQuery(text);
    assert.equal(free, 'quiet');
    return rows.filter(w => flags.sub.every(lang => model.hasSubtitle(w, lang)));
  };
  assert.deepEqual(matches('quiet SUB:EN'), [rows[1], rows[2]]);
  assert.deepEqual(matches('sub:ja quiet sub:en'), [rows[1]]);
});

test('sub:none selects missing or empty subtitle lists', () => {
  const rows = [{}, {subs:['ko']}, {subs:[]}];
  const {flags} = model.parseQuery('sub:none');
  assert.deepEqual(rows.filter(w => flags.sub.every(lang => model.hasSubtitle(w, lang))), [rows[0], rows[2]]);
});

test('all executable inline scripts parse', () => {
  let count = 0;
  for (const match of html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)) {
    if (!/\bsrc\s*=/.test(match[1]) && match[2].trim()) {
      new vm.Script(match[2], {filename: `library-inline-${++count}.js`});
    }
  }
  assert.ok(count > 0);
});
