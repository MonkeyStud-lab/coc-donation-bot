import React from 'react';
import {Icon} from './ui';

const labels = {buildings:'Builders', research:'Laboratory', pets:'Pets'};
type Kind = keyof typeof labels;
type Upgrade = {name?:string|null; estimated_end?:number|null};
type Check = {
  at:number; status:string; message?:string|null; availability?:[number,number]|null;
  estimated_ends?:number[];
  upgrades?:Upgrade[]; started_name?:string|null;
  previous_start?:{name:string; at:number};
};
export type Maintenance = {categories?:Partial<Record<Kind,Check>>};

function lastResult(kind:Kind, check:Check) {
  const {status, availability} = check;
  const builders = kind==='buildings';
  const busy = builders && availability
    ? `${availability[1]-availability[0]}/${availability[1]} busy` : 'Busy';
  switch(status) {
    case 'started': case 'built': return 'Upgrade started';
    case 'recovered': return 'Upgrade verified';
    case 'busy': return busy;
    case 'nothing_eligible':
      // Older pet checks recorded a busy slot as an empty candidate list.
      if (availability?.[0]===0) return busy;
      return 'No eligible upgrade';
    case 'waiting':
      if (check.message?.includes('all upgrades complete')) return 'Up to date';
      if (builders && availability) return `${availability[0]}/${availability[1]} free`;
      return 'Waiting';
    case 'needs_review': return 'Needs review';
    case 'no_room': return 'No room';
    case 'blocked': return 'Blocked';
    case 'changed': return 'Selection changed';
    case 'stopped': return 'Interrupted';
    default: return status?.replaceAll('_',' ') || 'Unknown';
  }
}

function remaining(end:number, now:number) {
  const minutes = Math.floor((end-now)/60);
  if (minutes >= 1440) return `${Math.floor(minutes/1440)}d ${Math.floor(minutes/60)%24}h`;
  if (minutes >= 60) return `${Math.floor(minutes/60)}h ${minutes%60}m`;
  return minutes ? `${minutes}m` : '<1m';
}

function validEnd(value?:number|null):value is number {
  return typeof value==='number' && Number.isFinite(value) && value>0;
}

function startedName(check:Check) {
  if (check.status!=='started') return null;
  // Older records only named the accepted purchase in the result sentence.
  return check.started_name?.trim() || check.message?.match(
    /^(.{1,64}) (?:purchase accepted \((?:menu|home|running)\)|upgrade is running|construction confirmed)$/
  )?.[1];
}

function timestamp(seconds:number, now:number) {
  const date = new Date(seconds*1000);
  if (!Number.isFinite(date.getTime()) || seconds<=0) return 'Unknown';
  const year = date.getFullYear()!==new Date(now*1000).getFullYear() ? 'numeric' : undefined;
  return <time dateTime={date.toISOString()} title={date.toLocaleString()}>
    {date.toLocaleString(undefined,{year,month:'short',day:'numeric',hour:'numeric',minute:'2-digit'})}
  </time>;
}

export function UpgradeStatus({maintenance,now}:{maintenance?:Maintenance;now:number}) {
  return <div className="maintenance-status">{(Object.keys(labels) as Kind[]).map(kind=>{
    const check = maintenance?.categories?.[kind];
    if (!check) return null;
    const rows = (check.upgrades ?? []).map(row=>({
      name:row.name?.trim(), end:validEnd(row.estimated_end)?row.estimated_end:null,
    })).sort((a,b)=>(a.end??Infinity)-(b.end??Infinity));
    // Numeric-only legacy timers have no slot identity. Never match by index.
    const named = rows.some(row=>row.name);
    const prior = !named && check.status==='busy' && check.previous_start;
    const started = startedName(check);
    const showStart = started && !rows.some(row=>row.name?.toLowerCase()===started.toLowerCase());
    const ends = (check.estimated_ends ?? []).filter(validEnd).sort((a,b)=>a-b);
    const next = ends[0];
    const expired = next!==undefined && next<=now;
    const attention = ['needs_review','blocked','changed','stopped','no_room'].includes(check.status);
    const idle = (check.availability && check.availability[0]===check.availability[1]
      && ['nothing_eligible','waiting'].includes(check.status))
      || (check.status==='waiting' && check.message?.includes('all upgrades complete'));
    const timing = expired ? 'Estimate passed' : next
      ? `${ends.length>1?'Next in':'Est.'} ${remaining(next,now)}${ends.length>1?'':' left'}`
      : idle ? 'No active timer' : 'Timer unavailable';
    return <details key={kind}>
      <summary>
        <span className="upgrade-heading">
          <i className={'status-dot '+(attention?'failed':next&&!expired?'connected':'working')}/>
          {labels[kind]}<span className="upgrade-result">{lastResult(kind, check)}</span><Icon name="chevron" size={14}/>
        </span>
        {named && rows.map(({name,end},i)=><span className="upgrade-item" key={i}>
          <span>{name || 'Name unavailable'}</span>
          <span className={end&&end>now?'countdown':''}>{!end?'Timer unavailable':
            end<=now?'Estimate passed':remaining(end,now)+' left'}</span>
        </span>)}
        {showStart && <span className="upgrade-start">Started <strong>{started}</strong></span>}
        {prior && <span className="upgrade-start">Last started <strong>{prior.name}</strong> · {timestamp(prior.at,now)}</span>}
        <span className="upgrade-timing">
          {!named&&<span className={next&&!expired?'countdown':''}>{timing}</span>}
          <span className="checked-at">Checked {timestamp(check.at,now)}</span>
        </span>
      </summary>
      <p>{check.message||lastResult(kind,check)}</p>
      {named && rows.some(row=>row.end)&&<div className="upgrade-estimates">
        <span>Estimated finish</span>
        {rows.map(({name,end},i)=>end&&<div key={i}>
          <span>{name||'Name unavailable'}</span>
          {end<=now?'Awaiting recheck':timestamp(end,now)}
        </div>)}
      </div>}
      {!named&&ends.length>0&&<div className="upgrade-estimates">
        <span>Estimated {ends.length>1?'finish times':'finish'}</span>
        {ends.map((end,i)=><div key={i}>{timestamp(end,now)}
          <span>{end<=now?'Awaiting recheck':remaining(end,now)+' left'}</span></div>)}
      </div>}
    </details>;
  })}</div>;
}
