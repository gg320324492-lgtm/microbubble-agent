import{a8 as r,ad as s,aK as a,aL as i,i as c,k as u,H as d}from"./index-JAlXYD8G.js";const t={prefix:Math.floor(Math.random()*1e4),current:0},I=Symbol("elIdInjection"),m=()=>c()?u(I,t):t,f=n=>{const e=m();!r&&e===t&&s("IdInjection",`Looks like you are using server rendering, you must provide a id provider to ensure the hydration process to be succeed
usage: app.provide(ID_INJECTION_KEY, {
  prefix: number,
  current: number,
})`);const o=a();return i(()=>d(n)||`${o.value}-id-${e.prefix}-${e.current++}`)},y=Symbol("formContextKey"),l=Symbol("formItemContextKey");export{I,y as a,m as b,l as f,f as u};
