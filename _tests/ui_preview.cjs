/* node _tests/ui_preview.cjs runs the browser suites that need SASA_TEST_URL.
   Serve only the UI and generated fixtures on a temporary loopback port. */
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const {spawn} = require('node:child_process');
const root = path.resolve(__dirname, '..');
const works = Array.from({length: 24}, (_, i) => {
  const album = i >= 20;
  const creator = album ? 'Rain and wind' : i < 8 ? 'Archive booth' : 'Listening room B';
  const title = 'Field recording ' + (i + 1);
  return {
    id: (album ? 'DLsite/Audio/' + creator + '/Storm' : creator) + '/' + title + '.wav',
    base: title, title, creator, kind:'audio', dur:180, thumb:'/thumb?id='+i, subs:['ja','en'],
    date:'2026-12-' + String(28 - i).padStart(2, '0'), added:1798000000 - i * 3600,
    platform:album ? 'dlsite' : 'youtube', tags:['rain','forest'], triggers:[{c:'rain',s:30}],
    hidden:i === 7, ...(album && {rating:4.7}),
    ...(i >= 21 && {grp:'storm', grpkind:'album', grptitle:'Storm'})
  };
});
const data = {
  '/library.json':works, '/library/revision':{revision:'fixture'},
  '/reviews.json':{[works[0].id]:{liked:true}},
  '/progress.json':Object.fromEntries(works.slice(0,3).map((w,i) =>
    [w.id, {dur:w.dur, sec:45, pct:.25, updated:123 - i}])),
  '/wiki.json':[], '/subs':{cues:[]}, '/triggers':{ranges:[]}
};
const silence = Buffer.alloc(44 + 8000 * 180, 128);
silence.write('RIFF'); silence.writeUInt32LE(silence.length - 8, 4); silence.write('WAVEfmt ', 8);
silence.writeUInt32LE(16, 16); silence.writeUInt16LE(1, 20); silence.writeUInt16LE(1, 22);
silence.writeUInt32LE(8000, 24); silence.writeUInt32LE(8000, 28); silence.writeUInt16LE(1, 32);
silence.writeUInt16LE(8, 34); silence.write('data', 36); silence.writeUInt32LE(silence.length - 44, 40);
const types = {'.js':'application/javascript','.css':'text/css','.html':'text/html','.ttf':'font/ttf','.woff2':'font/woff2'};
const server = http.createServer((req,res) => {
  const route = new URL(req.url,'http://localhost').pathname;
  function send(type,bytes){res.writeHead(200,{'Content-Type':type});res.end(bytes);}
  if(req.method !== 'GET')return send('application/json','{"ok":true}');
  if(route === '/audio')return send('audio/wav',silence);
  if(route === '/thumb' || route === '/pfp')return send('image/svg+xml','<svg xmlns="http://www.w3.org/2000/svg" width="300" height="180"><rect width="300" height="180" fill="#59496c"/></svg>');
  const file = /^\/(app|home|library|wiki|settings|gallery)$/.test(route) ? route.slice(1)+'.html'
    : /^\/(?:[a-z0-9-]+\.(?:js|css)|fonts\/[\w.-]+\.(?:woff2|ttf))$/i.test(route) ? route.slice(1) : null;
  if(file && fs.existsSync(path.join(root,file)))return send(types[path.extname(file)],fs.readFileSync(path.join(root,file)));
  send('application/json',JSON.stringify(data[route] || {}));
});
server.listen(0,'127.0.0.1',() => {
  const suites = process.argv.includes('--all')
    ? fs.readdirSync(__dirname).filter(file=>/\.test\.[cm]js$/.test(file))
    : ['home_shelves','gallery_page','library_creator_filter','library_explorer','library_slim_cards','sandbox-library'].map(s=>s+'.test.cjs');
  const run = spawn(process.execPath,['--test','--test-concurrency=3',...suites.map(s=>path.join(__dirname,s))],
    {stdio:'inherit',env:{...process.env,SASA_TEST_URL:'http://127.0.0.1:'+server.address().port}});
  run.once('close',code=>{process.exitCode=code ?? 1;server.close();});
});
