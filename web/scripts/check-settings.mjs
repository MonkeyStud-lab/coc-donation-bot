// Browser-independent component checks; never connects to Android or a profile.
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
const server=await createServer({server:{middlewareMode:true},appType:'custom',optimizeDeps:{noDiscovery:true,include:[]}});
try {
  const {SettingsPanel}=await server.ssrLoadModule('/src/SettingsPanel.tsx');
  const props={fields:[{key:'gui_theme',label:'Theme',description:'Preview immediately',kind:'choice',choices:['Modern','Ember'],section:'Interface',advanced:false}],
    values:{gui_theme:'Ember'},search:'',setSearch(){},advanced:false,setAdvanced(){},dirty:false,saving:false,restarting:false,
    saveDisabled:false,resetDisabled:false,save(){},reset(){},edit(){}};
  const render=changes=>renderToStaticMarkup(React.createElement(SettingsPanel,{...props,...changes}));
  const clean=render({});assert.ok(clean.includes('Theme'));assert.ok(!clean.includes('Discard'));assert.ok(!clean.includes('Save changes'));
  assert.ok(!clean.includes('account-context'));assert.ok(!clean.includes('>Stop<'));
  const appearance=render({dirty:true});assert.ok(appearance.includes('Save changes'));assert.ok(!appearance.includes('Save &amp; restart'));
  assert.ok(render({dirty:true,restarting:true}).includes('Save &amp; restart'));
  assert.ok(render({dirty:true,saving:true}).includes('Applying…'));
  const {harborPalette,paletteProperties}=await server.ssrLoadModule('/src/interfacePalettes.ts');
  assert.equal(harborPalette.bg,'#000000');
  const {UpgradeStatus}=await server.ssrLoadModule('/src/UpgradeStatus.tsx');
  const checked=Date.UTC(2026,11,25,12,30)/1000;
  const now=checked+7200;
  const categories={
    buildings:{at:checked,status:'busy',availability:[0,2],estimated_ends:[now+90000,now+3720]},
    research:{at:checked-60,status:'started',estimated_ends:[now+60],message:'Upgrade accepted'},
    pets:{at:checked-45*86400,status:'nothing_eligible',availability:[0,1]},
  };
  const cards=(when,records=categories)=>renderToStaticMarkup(React.createElement(UpgradeStatus,
    {maintenance:{categories:records},now:when}));
  const latest=cards(now);
  for(const text of ['2/2 busy','Next in 1h 2m','1d 1h left','Upgrade started','Est. 1m left','Pets','Busy',
      'Timer unavailable','Upgrade accepted',...Object.values(categories).map(item=>new Date(item.at*1000).toISOString())]){
    assert.ok(latest.includes(text),text);
  }
  assert.ok(!latest.includes('Check due'));
  assert.ok(cards(now+60).includes('Estimate passed'));
  assert.ok(cards(now+120).includes('Next in 1h 0m'));
  assert.ok(!cards(now+120).includes('Completed'));
  assert.ok(cards(now,{pets:{at:checked,status:'nothing_eligible',availability:[1,1]}}).includes('No eligible upgrade'));
  assert.ok(!cards(now,{research:categories.research}).includes('Pets'));
  assert.ok(cards(now,{research:{at:checked,status:'needs_review'}}).includes('Needs review'));
  const named={
    buildings:{at:checked,status:'busy',availability:[0,4],upgrades:[
      {name:'Army Camp',estimated_end:now+86400}, {name:'Gold Mine',estimated_end:now+7200},
      {name:null,estimated_end:now+1800}, {name:'Gold Mine',estimated_end:null}]},
    research:{at:checked,status:'busy',upgrades:[{name:'Electro Dragon',estimated_end:now+3600}]},
    pets:{at:checked,status:'busy',upgrades:[{name:'L.A.S.S.I',estimated_end:now+900}]},
  };
  const summary=html=>[...html.matchAll(/<summary>(.*?)<\/summary>/g)].map(m=>m[1].replace(/<[^>]*>/g,' '));
  const [builders,lab,pets]=summary(cards(now,named));
  assert.match(builders,/Name unavailable\s+30m left/);
  assert.match(builders,/Army Camp\s+1d 0h left/);
  assert.match(builders,/Gold Mine\s+2h 0m left/);
  assert.match(builders,/Gold Mine\s+Timer unavailable/);
  assert.match(lab,/Electro Dragon\s+1h 0m left/);
  assert.match(pets,/L\.A\.S\.S\.I\s+15m left/);
  assert.match(summary(cards(now+900,named))[2],/L\.A\.S\.S\.I\s+Estimate passed/);
  assert.ok(!cards(now+900,named).includes('Completed'));
  const old={at:checked,status:'started',message:'Gold Storage purchase accepted (menu)'};
  assert.match(summary(cards(now,{buildings:old}))[0],/Started\s+Gold Storage/);
  const previous_start={name:'Archer Tower',at:checked-3600};
  const previous=cards(now,{buildings:{...categories.buildings,previous_start}});
  assert.match(summary(previous)[0],/Last started\s+Archer Tower/);
  assert.ok(previous.includes(new Date(previous_start.at*1000).toISOString()));
  assert.ok(!cards(now,{buildings:{...named.buildings,previous_start}}).includes('Archer Tower'));
  assert.ok(!summary(cards(now,{buildings:{...old,status:'blocked',started_name:'Gold Storage'}}))[0].includes('Gold Storage'));
  assert.ok(!cards(now,{research:{...old,started_name:'<script>unsafe</script>'}}).includes('<script>'));
  console.log('Account status, last check, countdown and expiry passed');
  function luminance(hex){
    const rgb=hex.match(/[0-9a-f]{2}/gi).map(x=>parseInt(x,16)/255)
      .map(x=>x<=.04045?x/12.92:((x+.055)/1.055)**2.4);
    return rgb[0]*.2126+rgb[1]*.7152+rgb[2]*.0722;
  }
  function contrast(a,b){const values=[luminance(a),luminance(b)].sort((a,b)=>a-b);return (values[1]+.05)/(values[0]+.05);}
  for(const palette of [harborPalette]){
    for(const surface of [palette.bg,palette.sidebar,palette.surface,palette.surface_hover]){
      for(const ink of [palette.text,palette.text_secondary,palette.accent,palette.error,palette.success])
        assert.ok(contrast(ink,surface)>=4.5,ink+' on '+surface+' needs readable contrast');
    }
    assert.ok(contrast(palette.accent_fg,palette.accent)>=4.5);
    assert.ok(contrast('#ffffff',palette.danger)>=4.5);
    assert.ok(contrast('#ffffff',palette.cobalt)>=4.5);
    assert.ok(contrast(palette.border,palette.field_bg)>=3,'Input boundaries need 3:1 contrast');
    for(const meter of [palette.gold,palette.elixir,palette.dark_elixir])
      assert.ok(contrast(meter,palette.surface)>=3);
    assert.equal(paletteProperties(palette)['--field-bg'],palette.field_bg);
    const blend=(hex,base,alpha)=>'#'+hex.match(/[0-9a-f]{2}/gi)
      .map((part,i)=>Math.round(parseInt(part,16)*alpha+parseInt(base.slice(1+i*2,3+i*2),16)*(1-alpha)).toString(16).padStart(2,'0')).join('');
    for(const backdrop of ['#000000','#ffffff']){
      const glass=blend('#05080e',backdrop,.78);
      for(const ink of [palette.text,palette.text_secondary,palette.accent,palette.brass])
        assert.ok(contrast(ink,glass)>=4.5,'Translucent panels must stay readable');
    }
  }
  console.log('Settings component checks passed');
  console.log('Harbor palette: readable text, actions, fields, and resource meters passed');
} finally {await server.close();}
