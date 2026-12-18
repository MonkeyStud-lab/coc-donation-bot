import {useEffect, useLayoutEffect, useRef, useState} from 'react';
import {EmptyState, Icon} from './ui';

type Point = [number, number];
type Choice = {decision:'close'; x:number; y:number} | {decision:'unsafe'};
type Label = Choice & {revision:number};
type Incident = {
  id:string; profile:string; name:string; width:number; height:number;
  count:number; last_seen:string; reason:keyof typeof reasons; risk:keyof typeof warnings;
  suggestion:Point|null; label:Label|null;
};
type Queue = {items:Incident[]; warnings:{name:string; message:string}[]};
type Props = {api:(path:string, method?:string, body?:unknown)=>Promise<any>; base:string};

const reasons = {
  unfamiliar:'Unrecognized popup',
  ambiguous:'Close control could not be verified',
  persistent:'Popup stayed on screen after recovery',
};
const warnings = {
  payment:'Possible price or purchase prompt. Check for a separate close button.',
  action:'An action such as Claim, Watch or Confirm may be present. Check the X carefully.',
  uncertain:'The text did not establish what the controls do.',
  unavailable:'Text recognition was unavailable for this screenshot.',
};
const path = (item:Incident) => 'library/popups/'+item.profile+'/'+item.id;

export function PopupReview({api, base}:Props) {
  const [queue,setQueue] = useState<Queue>();
  const [reviewed,setReviewed] = useState(false);
  const [index,setIndex] = useState(0);
  const [error,setError] = useState(''), [message,setMessage] = useState('');
  const [saving,setSaving] = useState(false);
  useEffect(()=>{
    let active=true;
    api('library/popups').then(data=>{if(active)setQueue(data)})
      .catch(err=>{if(active)setError(err.message)});
    return ()=>{active=false};
  },[api]);

  const items=queue?.items??[];
  const pending=items.filter(item=>!item.label).length;
  const group=items.filter(item=>!!item.label===reviewed);
  const current=Math.max(0,Math.min(index,group.length-1));
  const item=group[current];
  function move(to:number, done=reviewed) {
    setIndex(to); setReviewed(done); setMessage(''); setError('');
  }
  async function save(choice:Choice) {
    if(!queue||!item||saving)return;
    setSaving(true); setMessage(''); setError('');
    try {
      const label=await api(path(item)+'/label','PUT',{...choice,revision:item.label?.revision??0});
      setQueue({...queue,items:items.map(row=>row===item?{...row,label}:row)});
      setMessage('Saved for '+item.name+' · '+(label.decision==='unsafe'?'No safe close':'X marked'));
    } catch(err) {
      setError((err as Error).message);
    } finally {setSaving(false)}
  }
  return <section className="popup-review" aria-label="Archived popup reviews">
    {queue?.warnings.map((w,i)=><div className="popup-warning" key={i} role="status"><b>{w.name}</b> · {w.message}</div>)}
    {queue&&<div className="popup-queue">
      <div className="tabs" aria-label="Review state">
        <button className={!reviewed?'selected':''} aria-pressed={!reviewed} disabled={saving} onClick={()=>move(0,false)}>Pending ({pending})</button>
        <button className={reviewed?'selected':''} aria-pressed={reviewed} disabled={saving} onClick={()=>move(0,true)}>Reviewed ({items.length-pending})</button>
      </div>
      {item&&<div className="popup-pager">
        <button className="icon-button" disabled={saving||!current} aria-label="Previous popup" onClick={()=>move(current-1)}><Icon name="chevron" style={{transform:'rotate(180deg)'}}/></button>
        <span>{current+1} of {group.length}</span>
        <button className="icon-button" disabled={saving||current===group.length-1} aria-label="Next popup" onClick={()=>move(current+1)}><Icon name="chevron"/></button>
      </div>}
    </div>}
    {error&&<div role="alert">{error}</div>}
    {message&&<div className="popup-saved" role="status"><Icon name="check" size={16}/>{message}</div>}
    {!queue&&!error&&<p role="status">Loading saved screenshots…</p>}
    {queue&&!item&&<EmptyState icon={items.length?'check':'image'}>
      {!items.length?'No popups saved yet. Check Screenshot collection in Settings.':
        reviewed?'No reviewed popups yet.':'All saved popups have been reviewed.'}
    </EmptyState>}
    {item&&<Editor key={path(item)+'/'+(item.label?.revision??0)} item={item} base={base} save={save} saving={saving}/>}
  </section>
}

function Editor({item,base,save,saving}:{item:Incident; base:string; save:(choice:Choice)=>void; saving:boolean}) {
  const [ready,setReady] = useState(false), [failed,setFailed] = useState(false);
  const [choice,setChoice]=useState<Choice|null>(item.label);
  const [zoom,setZoom]=useState(false);
  const viewport=useRef<HTMLDivElement>(null);
  const point=choice?.decision==='close'?[choice.x,choice.y]:choice?null:item.suggestion;
  useLayoutEffect(()=>{
    const el=viewport.current;
    if(!el||!zoom)return;
    // Start on the candidate. Let touch scrolling move to any other control.
    el.scrollLeft=el.scrollWidth*(point?point[0]/item.width:.85)-el.clientWidth/2;
    el.scrollTop=el.scrollHeight*(point?point[1]/item.height:.12)-el.clientHeight/2;
  },[zoom]);
  const disabled=!ready||saving;
  const changed=choice&&(choice.decision!==item.label?.decision||
    (choice.decision==='close'&&item.label?.decision==='close'&&(choice.x!==item.label.x||choice.y!==item.label.y)));
  function mark(x:number,y:number) {
    if(!disabled)setChoice({decision:'close',x:Math.max(0,Math.min(item.width-1,Math.floor(x))),
      y:Math.max(0,Math.min(item.height-1,Math.floor(y)))});
  }
  return <article className="popup-editor panel">
    <header>
      <div className="popup-meta">{item.name} · {new Date(item.last_seen).toLocaleString()} · Seen {item.count}×</div>
      <h2>{reasons[item.reason]}</h2>
      <p>{warnings[item.risk]}</p>
    </header>
    {failed?<div role="alert">This screenshot is no longer available. Refresh the library.</div>:
      <div ref={viewport} className={'popup-viewport'+(zoom?' zoomed':'')}>
      <button type="button" className="popup-image" disabled={disabled} aria-label="Mark the X on this saved screenshot"
        aria-describedby="popup-hint"
        onClick={e=>{
          if(e.detail===0){mark(point?.[0]??item.width/2,point?.[1]??item.height/2);return}
          const rect=e.currentTarget.getBoundingClientRect();
          mark((e.clientX-rect.left)*item.width/rect.width,(e.clientY-rect.top)*item.height/rect.height);
        }}
        onKeyDown={e=>{
          const delta=({ArrowLeft:[-1,0],ArrowRight:[1,0],ArrowUp:[0,-1],ArrowDown:[0,1]} as Record<string,Point>)[e.key];
          if(!delta)return;
          e.preventDefault();
          const step=e.shiftKey?10:1;
          mark((point?.[0]??item.width/2)+step*delta[0],(point?.[1]??item.height/2)+step*delta[1]);
        }}>
        <img alt={'Saved popup for '+item.name} draggable={false} src={base+'/api/'+path(item)+'/image'}
          width={item.width} height={item.height} onLoad={e=>{
            const image=e.currentTarget;
            if(image.naturalWidth===item.width&&image.naturalHeight===item.height)setReady(true);
            else setFailed(true)
          }} onError={()=>setFailed(true)}/>
        {point&&ready&&<span aria-hidden="true" className={'popup-pin'+(!choice?' suggested':'')}
          style={{left:100*(point[0]+.5)/item.width+'%',top:100*(point[1]+.5)/item.height+'%'}}/>}
      </button>
      </div>}
    <div className="popup-controls">
      <div className="popup-mark" aria-live="polite">
        <span>{choice?.decision==='unsafe'?'No safe close selected':point?
          (choice?'Marked X':'Suggested X')+' · '+point.join(', '):'No X suggested'}</span>
        <button disabled={disabled} onClick={()=>setZoom(value=>!value)}>{zoom?'Show all':'Zoom in'}</button>
      </div>
      <p id="popup-hint">Tap the X on the saved image or choose “No safe close”. Labels stay local and never control the game.</p>
      <div className="popup-buttons">
        {item.suggestion&&<button disabled={disabled} onClick={()=>mark(...item.suggestion!)}>Use suggested X</button>}
        <button disabled={disabled} aria-pressed={choice?.decision==='unsafe'} onClick={()=>setChoice({decision:'unsafe'})}>No safe close</button>
        <button className="primary" disabled={disabled||!changed} onClick={()=>choice&&save(choice)}>
          <Icon name="check" size={17}/>{saving?'Saving…':'Save label'}
        </button>
      </div>
    </div>
  </article>
}
