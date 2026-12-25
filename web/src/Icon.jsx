import React from 'react';

const shapes = {
  info: <><circle cx="12" cy="12" r="9.5"/><path d="M12 11v6m0-10v.25"/></>,
  jobs: <><rect x="3" y="3" width="7" height="7" rx="1.6"/><rect x="14" y="3" width="7" height="7" rx="1.6"/><rect x="3" y="14" width="7" height="7" rx="1.6"/><rect x="14" y="14" width="7" height="7" rx="1.6"/></>,
  history: <path d="M3 4v5h5M3.6 9A9 9 0 1 1 3 15m9-8v5l3.5 2"/>,
  archive: <><rect x="2.5" y="4" width="19" height="4.5" rx="1.2"/><path d="M4 9v10a1.5 1.5 0 0 0 1.5 1.5h13A1.5 1.5 0 0 0 20 19V9m-11 4h6"/></>,
  agent: <><rect x="3" y="6.5" width="18" height="14" rx="4"/><path d="M12 3v3m-4 6v1m8-1v1m-6 3.5h4M1 12v3m22-3v3"/></>,
  experiments: <path d="M8 3h8m-6 0v6L4 19.4A1.1 1.1 0 0 0 5 21h14a1.1 1.1 0 0 0 1-1.6L14 9V3M8 13h8"/>,
  results: <path d="M3 3v16.5A1.5 1.5 0 0 0 4.5 21H21M7.5 16v-5M13 16V5m5.5 11V8"/>,
  activity: <path d="M2 12h5l3-9 4 18 3-9h5"/>,
  computer: <><rect x="2" y="4" width="20" height="13.5" rx="2"/><path d="M12 18v3m-4 0h8"/></>,
  settings: <><path d="M4 6h4m4 0h8M4 12h11m4 0h1M4 18h2m4 0h10"/><circle cx="10" cy="6" r="2"/><circle cx="17" cy="12" r="2"/><circle cx="8" cy="18" r="2"/></>,
  cpu: <><rect x="5" y="5" width="14" height="14" rx="2"/><rect x="9" y="9" width="6" height="6" rx=".8"/><path d="M9 2v3m6-3v3m-6 14v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3"/></>,
  gpu: <><rect x="2" y="6" width="19" height="12" rx="2"/><circle cx="9" cy="12" r="3"/><path d="M15 10h2m-2 4h2M5 18v2h11v-2"/></>,
  memory: <><rect x="2" y="6" width="20" height="12" rx="2"/><path d="M6 10v3m4-3v3m4-3v3m4-3v3M6 18v2m4-2v2m4-2v2m4-2v2"/></>,
  fan: <><circle cx="12" cy="12" r="2"/>{[0,120,240].map(d=><path key={d} transform={'rotate('+d+' 12 12)'} d="M10.4 10.8C7 6 8.1 1.9 12.6 2c4 .1 5 4.2 1 8.6"/>)}</>,
  shield: <path d="M12 2 4 5v6c0 5 3.6 8.7 8 11 4.4-2.3 8-6 8-11V5l-8-3Zm-3.5 10 2.5 2.5 5-5"/>,
  search: <><circle cx="10.5" cy="10.5" r="6.8"/><path d="m16 16 5 5"/></>,
  go: <path d="M4 12h16m-6-6 6 6-6 6"/>,
  next: <path d="m9 5 7 7-7 7"/>,
  back: <path d="M20 12H4m6-6-6 6 6 6"/>,
  pause: <path d="M8 5v14M16 5v14" strokeWidth="3"/>,
  play: <path d="M6 4.5 19 12 6 19.5z"/>,
  menu: <path d="M3 6h18M3 12h18M3 18h18"/>,
  close: <path d="m5 5 14 14M19 5 5 19"/>,
  done: <path d="m5 12 4.5 4.5L19 7"/>,
  warning: <><circle cx="12" cy="12" r="9.5"/><path d="M12 7v6m0 3v.25"/></>,
  clock: <><circle cx="12" cy="12" r="9.5"/><path d="M12 7v5l3.5 2"/></>,
  refresh: <path d="M20 4v5h-5m-11 11v-5h5m11-6a8.5 8.5 0 0 0-15.8-1M4 15a8.5 8.5 0 0 0 15.8 1"/>,
};

export function Icon({ name, size = 18, className = '' }) {
  return <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true" className={'ml-icon ' + className}
    fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">{shapes[name]}</svg>;
}

export function Brand() {
  return <span className="ml-brand">
    <svg width="32" height="32" viewBox="0 0 32 32" aria-hidden="true">
      <rect x="0" y="0" width="32" height="32" rx="9" fill="var(--brand-ink)"/>
      <path d="M7 20v-7m6 10V9m6 12V12m6 5V8" stroke="var(--brand-wave)" strokeWidth="3.1" strokeLinecap="round"/>
    </svg>
    ML Progress
  </span>;
}
