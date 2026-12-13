import './styles/index.css';
import { createRoot } from 'react-dom/client';
import { App } from './App.tsx';
import { createSession } from './core/session/session.ts';
import { createRouter } from './core/state/router.ts';

const root = document.getElementById('root');
if (!root) throw new Error('Cloudrift root not found');
createRoot(root).render(<App controller={createSession()} router={createRouter(window)} />);

