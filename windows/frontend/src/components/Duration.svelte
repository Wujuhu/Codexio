<script context="module" lang="ts">
 const clocks=new Set<(stamp:number)=>void>();
 let sharedTimer:ReturnType<typeof setInterval>|undefined;
 function subscribeClock(listener:(stamp:number)=>void){
  clocks.add(listener);
  if(sharedTimer===undefined)sharedTimer=setInterval(()=>{const stamp=Date.now();for(const tick of clocks)tick(stamp)},1000);
  return()=>{clocks.delete(listener);if(!clocks.size&&sharedTimer!==undefined){clearInterval(sharedTimer);sharedTimer=undefined}};
 }
</script>
<script lang="ts">
 import{onMount}from'svelte';
 import{type Row}from'../lib/api';
 import{tr}from'../lib/i18n';
 import{duration,durationMilliseconds,runningDuration,tpsLabel,ttftLabel}from'./logFormat';
 import RequestLines from './RequestLines.svelte';
 export let record:Row={};
 export let showTPS=false;
 let element:HTMLSpanElement;let now=Date.now();let visible=false;let foreground=false;
 let unsubscribe:(()=>void)|undefined;
 $: active=runningDuration(record,now);
 $: elapsed=durationMilliseconds(record,now);
 $: antigravity=record.client_kind==='antigravity';
 $: basis=record.duration_source==='antigravity_model_calls'
  ?tr('累计模型调用耗时')
  :active&&antigravity?tr('自本轮请求开始计时'):'';
 $: tps=showTPS?tpsLabel(record,'TPS',antigravity?'generation':'average'):'';
 $: tpsHint=showTPS?[
  ...(antigravity?[`${tr('生成 TPS')}: ${tpsLabel(record,'tokens/s','generation')}`]:[]),
  `${antigravity?tr('平均 TPS'):'TPS'}: ${tpsLabel(record,'tokens/s')}`,
  `TTFT: ${ttftLabel(record)}`
 ].join('\n'):'';
 $: configure(active&&visible&&foreground);
 function stop(){unsubscribe?.();unsubscribe=undefined}
 function configure(ticking:boolean){
  if(!ticking){stop();return}
  if(unsubscribe)return;
  now=Date.now();
  unsubscribe=subscribeClock(stamp=>{now=stamp;if(!runningDuration(record))stop()});
 }
 onMount(()=>{
  const visibility=()=>{foreground=!document.hidden&&document.hasFocus();now=Date.now()};
  visibility();
  document.addEventListener('visibilitychange',visibility);
  window.addEventListener('focus',visibility);window.addEventListener('blur',visibility);
  const observer=new IntersectionObserver(entries=>{visible=entries[0]?.isIntersecting??false;if(visible)now=Date.now()});
  observer.observe(element);
  return()=>{observer.disconnect();document.removeEventListener('visibilitychange',visibility);window.removeEventListener('focus',visibility);window.removeEventListener('blur',visibility);stop()};
 });
</script>
<span bind:this={element} class:two-line={showTPS} title={showTPS||!basis?undefined:basis}>{#if showTPS}<RequestLines primary={duration(elapsed)} primaryTitle={basis} secondary={tps} secondaryTitle={tpsHint}/>{:else}{duration(elapsed)}{/if}</span>
<style>
 .two-line{display:block;min-width:0;max-width:100%;text-align:inherit}
</style>
