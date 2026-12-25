// Only the local build imports these controls. Helpers, presets and the dialog share
// one edit model so a stream update cannot replace a user's in-progress changes.
import { Machine, machine } from './platform.js';
import { useEffect, useId, useRef, useState } from 'react';
import { useApi } from './controls.jsx';
import { useApp, useLive } from './ui.jsx';
import { Icon } from './Icon.jsx';

const chips = ['cpu', 'gpu'];
const off = 96; // the final slider stop, immediately after the highest supported percentage
const field = chip => chip + '_cap_pct';
const choices = [30, 50, 75, 0];
const asInput = n => n ? String(n) : null;
const valid = value => value === null || (/^[0-9]+$/.test(value) && +value >= 10 && +value <= 95);

export function usageLimit(state, chip) {
  const pct = state.settings?.[field(chip)] ?? state[chip + '_cap']?.limit_pct;
  return Number.isInteger(pct) && pct > 0 ? pct : 0;
}

function statusText(state, chip) {
  const cap = state[chip + '_cap'];
  if (!usageLimit(state,chip)) return '';
  if (chip === 'gpu') {
    if (!Number.isFinite(state.mac?.gpu_pct)) return 'GPU reading unavailable. Limiting resumes when readings return.';
    return cap?.action || 'Waiting for the next GPU reading.';
  }
  if (cap?.unreachable) return 'Other processes already use the available CPU budget.';
  if (cap?.active && cap?.duty <= 0.2 && cap?.total_pct > cap?.limit_pct)
    return 'CPU use is still high at the slowest safe job speed.';
  if (cap?.active) return `Slowing managed ${machine()} jobs.`;
  return 'Watching CPU use.';
}

export function UsageStatus({chip}) {
  const {state} = useLive();
  const message = statusText(state,chip);
  return message ? <p className={'limit-status' + (state[chip+'_cap']?.unreachable ? ' limit-warning' : '')}>{message}</p> : null;
}

function LimitField({chip,value,change,changed}) {
  const {state} = useLive();
  const label = chip.toUpperCase();
  const current = state.mac?.[chip+'_pct'];
  const error = !valid(value);
  const unsupported = !(field(chip) in (state.settings || {}));
  const slider = value === null ? off : Math.max(10,Math.min(95,Number(value) || 10));
  const errorId = useId();
  return <fieldset className={'limit-field limit-'+chip} disabled={unsupported} aria-label={label + ' limit'}>
    <div className="limit-head">
      <Icon name={chip} size={19}/>
      <strong>{label}</strong>
      <span className="limit-now">{Number.isFinite(current) ? Math.round(current)+'% now' : 'No reading'}</span>
      <label className={'limit-amount'+(error?' has-error':'')}>
        <input type="number" inputMode="numeric" min="10" max="95" step="1"
          aria-label={label+' limit percentage'} aria-invalid={error}
          aria-describedby={error ? errorId : undefined} autoComplete="off"
          placeholder="Off" value={value ?? ''} onChange={event=>change(event.target.value)}/>
        {value!==null && <span aria-hidden="true">%</span>}
      </label>
    </div>
    <input className={'limit-range'+(value===null?' is-off':'')} type="range"
      aria-label={label+' usage target'} min="10" max={off} step="1" value={slider}
      aria-valuetext={slider===off ? 'No limit' : slider+'%'}
      style={{'--fill': ((slider-10)/(off-10)*100)+'%'}}
      onChange={e=>change(+e.target.value===off ? null : e.target.value)}/>
    <div className="limit-presets">
      {choices.map(n=><button type="button" key={n} aria-pressed={value===asInput(n)}
        onClick={()=>change(asInput(n))}>{n ? n+'%' : 'No limit'}</button>)}
    </div>
    {unsupported ? <p className="limit-status limit-warning">{label} limits need a coordinator update.</p> :
      error ? <p className="limit-status" id={errorId} role="alert">Enter a whole number from 10 to 95 or choose No limit.</p> :
      !changed ? <UsageStatus chip={chip}/> : null}
  </fieldset>;
}

export function LimitsEditor({close}) {
  const {state} = useApp();
  const {call,toast} = useApi();
  const [draft,setDraft] = useState({});
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState('');
  const saved = chip=>asInput(usageLimit(state,chip));
  const value = chip=>Object.hasOwn(draft,chip) ? draft[chip] : saved(chip);
  const edited = chips.filter(chip=>value(chip)!==saved(chip));
  const invalid = edited.some(chip=>!valid(value(chip)));
  const reset = () => {setDraft({});setError('');};
  const apply = async e => {
    e.preventDefault();
    if (busy || invalid || !edited.length) return;
    // Submit both changed limits together. Never rewrite unrelated defaults or a
    // limit that another dashboard changed while this sheet was open.
    const patch = Object.fromEntries(edited.map(chip=>[field(chip), Number(value(chip))]));
    setBusy(true);
    setError('');
    const result = await call('PUT','/settings',patch);
    setBusy(false);
    if (result?.mock) { reset(); close?.(); return; }
    if (!result || !Object.keys(patch).every(key=>result[key]===patch[key])) {
      setError('Could not confirm these limits. Check the connection and try again.');
      return;
    }
    const summary = edited.map(chip=>chip.toUpperCase()+' '+(result[field(chip)] ? result[field(chip)]+'%' : 'unlimited'));
    toast('Limits saved · '+summary.join(' · '),'ok');
    reset();
    close?.();
  };
  return <form className="limit-form" onSubmit={apply} noValidate>
    <p className="limit-intro">Set a target for total use on this {machine()}. Choose 10–95% or leave either limit off.</p>
    <fieldset className="limit-pair" disabled={busy}>
      {chips.map(chip=><LimitField key={chip} chip={chip} value={value(chip)} changed={edited.includes(chip)}
        change={v=>{setDraft(prev=>({...prev,[chip]:v}));setError('');}}/>)}
    </fieldset>
    <p className="limit-scope"><Icon name="info" size={16}/><span>CPU limits slow managed {machine()} jobs. GPU limits slow only jobs that requested the {machine()} GPU. Other apps and short bursts can push usage above either target.</span></p>
    {error && <p role="alert" className="limit-status">{error}</p>}
    <div className="limit-actions">
      <button type="button" className="btn" onClick={close || reset} disabled={busy || (!close && !edited.length)}>{close?'Cancel':'Discard'}</button>
      <button className="btn btn-primary" type="submit" disabled={busy || invalid || !edited.length}>{busy?'Saving…':'Apply limits'}</button>
    </div>
  </form>;
}

function LimitsDialog({chip,close}) {
  const dialog = useRef(null);
  useEffect(()=>{
    const element = dialog.current;
    const overflow = document.body.style.overflow;
    document.body.style.overflow='hidden';
    element.showModal();
    if (chip) element.querySelector('.limit-'+chip+' .limit-range')?.focus({preventScroll:true});
    return ()=>{element.close();document.body.style.overflow=overflow;};
  },[chip]);
  return <dialog className="limit-dialog" aria-label="CPU & GPU limits" ref={dialog}
    onCancel={e=>{e.preventDefault();close();}}
    onClick={e=>{if (e.target===e.currentTarget) close();}}>
    <div className="limit-inner">
      <header><h2>CPU &amp; GPU limits</h2>
        <button type="button" aria-label="Close limits" className="ml-icon-button" onClick={close}><Icon name="close" size={20}/></button>
      </header>
      <LimitsEditor close={close}/>
    </div>
  </dialog>;
}

export function LimitsButton({chip,children,className,entry=false, ...props}) {
  // A link opens only the editor. Percentages always require an explicit Apply.
  const [open,setOpen] = useState(()=>entry && new URLSearchParams(location.search).get('limits')==='1');
  const trigger = useRef(null);
  useEffect(()=>{
    if (!entry) return;
    const url = new URL(location.href);
    if (url.searchParams.get('limits')==='1') {
      url.searchParams.delete('limits');
      history.replaceState(history.state,'',url);
    }
  },[entry]);
  const close = () => {setOpen(false);requestAnimationFrame(()=>trigger.current?.focus({preventScroll:true}));};
  return <>
    <button type="button" className={className || 'btn ml-limit-open'} ref={trigger}
      aria-haspopup="dialog" aria-label={chip ? undefined : 'CPU & GPU limits'} onClick={()=>setOpen(true)} {...props}>
      {children || <><Icon name="settings" size={16}/><span><span className="limit-wide">CPU &amp; GPU </span>limits</span></>}
    </button>
    {open && <LimitsDialog chip={chip} close={close}/>}
  </>;
}
