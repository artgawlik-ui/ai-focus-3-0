import {useLayoutEffect,useRef,type KeyboardEvent,type ReactNode} from 'react';
import {X} from 'lucide-react';

const focusable = 'button, a[href], input:not([type="hidden"]), select, textarea, [tabindex], [contenteditable="true"]';

export function FocusDialog({title,children,onClose}:{title:string;children:ReactNode;onClose:()=>void}){
 const ref=useRef<HTMLDialogElement>(null);
 const close=useRef<HTMLButtonElement>(null);
 useLayoutEffect(()=>{
  const dialog=ref.current!;
  const opener=document.activeElement;
  dialog.showModal();
  close.current?.focus({preventScroll:true});
  return ()=>{
   if(dialog.open)dialog.close();
   if(opener instanceof HTMLElement&&opener.isConnected)opener.focus({preventScroll:true});
  };
 },[]);
 function keepTabInside(event:KeyboardEvent<HTMLDialogElement>){
  if(event.key!=='Tab')return;
  const dialog=event.currentTarget;
  const fields=Array.from(dialog.querySelectorAll<HTMLElement>(focusable)).filter(node=>
    node.tabIndex>=0&&!node.matches(':disabled')&&!node.closest('[inert]')&&
    node.getClientRects().length>0&&getComputedStyle(node).visibility==='visible');
  const first=fields[0],last=fields[fields.length-1];
  if(!first){event.preventDefault();return;}
  if(event.shiftKey&&document.activeElement===first){
   event.preventDefault();last.focus();
  }else if(!event.shiftKey&&document.activeElement===last){
   event.preventDefault();first.focus();
  }
 }
 return <dialog ref={ref} className="overlay focus-dialog" aria-label={title} aria-modal="true"
  onCancel={event=>{event.preventDefault();onClose();}}
  onKeyDown={keepTabInside}
  onClick={event=>{if(event.target===event.currentTarget)onClose();}}>
  <section className="modal">
   <header><h2>{title}</h2><button ref={close} className="icon-btn" type="button" aria-label="Zamknij" onClick={onClose}><X size={22}/></button></header>
   {children}
  </section>
 </dialog>;
}
