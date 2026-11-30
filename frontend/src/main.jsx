import React from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import { MotionProvider } from './motion';
import { UiProvider } from './ui';
import './design.css';

createRoot(document.getElementById('root')).render(<MotionProvider><UiProvider><App/></UiProvider></MotionProvider>);

// Installable app that opens without a connection (needs https or localhost). The service worker never caches /api.
if ('serviceWorker' in navigator && window.isSecureContext) {
  window.addEventListener('load', () => navigator.serviceWorker.register('/sw.js').catch(() => {}));
}
