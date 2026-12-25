import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import './theme.js';
import App from './App.jsx';
import './styles.css';
import './workspace.css';

createRoot(document.getElementById('root')).render(<StrictMode><App /></StrictMode>);
