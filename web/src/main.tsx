import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'

// Follow the system light/dark setting (shadcn themes switch on the .dark class).
const mq = window.matchMedia('(prefers-color-scheme: dark)')
const applyTheme = () => document.documentElement.classList.toggle('dark', mq.matches)
applyTheme()
mq.addEventListener('change', applyTheme)
import App from './App.tsx'

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
)

// Older iOS Safari still pinch-zooms the page through gesture events.
document.addEventListener('gesturestart', (e) => e.preventDefault())
