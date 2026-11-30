import React, { useState } from 'react';
import { API_BASE_URL } from '../config';
import './AuthModal.css';

export default function AuthModal({ initialMode = 'login', onClose, onAuth }) {
  const [mode, setMode] = useState(initialMode === 'register' ? 'register' : 'login');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  const submit = async (e) => {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      const res = await fetch(`${API_BASE_URL}/auth/${mode}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: username.trim(), password }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        const detail = Array.isArray(body.detail)
          ? body.detail.map((d) => d.msg).join('; ')
          : body.detail || `Server error: ${res.status}`;
        throw new Error(detail);
      }
      if (!body.token || !body.username) throw new Error('Bad auth response');
      if (onAuth) onAuth({ username: body.username, token: body.token });
    } catch (err) {
      setError(err.message || 'Sign-in failed');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-label={mode === 'login' ? 'Sign in' : 'Create account'}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="modal-tabs" role="tablist">
          <button
            type="button"
            className={mode === 'login' ? 'modal-tab active' : 'modal-tab'}
            onClick={() => { setMode('login'); setError(null); }}
          >
            Sign in
          </button>
          <button
            type="button"
            className={mode === 'register' ? 'modal-tab active' : 'modal-tab'}
            onClick={() => { setMode('register'); setError(null); }}
          >
            Register
          </button>
        </div>
        <form onSubmit={submit} className="modal-form">
          <label>
            Username
            <input
              type="text"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              autoComplete="username"
              required
            />
          </label>
          <label>
            Password{mode === 'register' ? ' (8+ characters)' : ''}
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete={mode === 'login' ? 'current-password' : 'new-password'}
              required
            />
          </label>
          {error && <p className="modal-error">{error}</p>}
          <div className="modal-actions">
            <button type="button" className="modal-cancel" onClick={onClose}>
              Cancel
            </button>
            <button type="submit" className="modal-submit" disabled={busy}>
              {busy ? '…' : mode === 'login' ? 'Sign in' : 'Create account'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
