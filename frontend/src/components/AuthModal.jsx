import React, { useState } from 'react';
import {
  FIREBASE_CONFIGURED,
  fbRegister,
  fbLogin,
  fbResendVerification,
  fbSendPasswordReset,
  fbErrorMessage,
} from '../firebase';
import './AuthModal.css';

const RESET_SENT_INFO =
  'If an account exists for this email, a password reset link is on its way — check your inbox.';

export default function AuthModal({ initialMode = 'login', onClose, onAuth, notice }) {
  const [mode, setMode] = useState(initialMode === 'register' ? 'register' : 'login');
  const [view, setView] = useState('auth'); // 'auth' | 'reset'
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [info, setInfo] = useState(null);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  const submit = async (e) => {
    e.preventDefault();
    setError(null);
    setInfo(null);
    if (!FIREBASE_CONFIGURED) {
      setError(
        'Missing Firebase config — rebuild the frontend with your Firebase Web app keys.'
      );
      return;
    }
    setBusy(true);
    try {
      if (mode === 'register') {
        const user = await fbRegister(email.trim(), password);
        setInfo(
          `Verification email sent to ${user.email}. Click the link, then sign in.`
        );
        setMode('login');
      } else {
        const user = await fbLogin(email.trim(), password);
        if (!user.emailVerified) {
          setInfo(
            'Email not verified yet — click the link in your inbox, then try again.'
          );
          return;
        }
        const token = await user.getIdToken();
        if (onAuth) onAuth({ username: user.email, token });
      }
    } catch (err) {
      setError(fbErrorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const resend = async () => {
    setError(null);
    setInfo(null);
    if (!FIREBASE_CONFIGURED) {
      setError(
        'Missing Firebase config — rebuild the frontend with your Firebase Web app keys.'
      );
      return;
    }
    setBusy(true);
    try {
      await fbResendVerification();
      setInfo('Verification email re-sent.');
    } catch (err) {
      setError(fbErrorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const submitReset = async (e) => {
    e.preventDefault();
    setError(null);
    setInfo(null);
    if (!FIREBASE_CONFIGURED) {
      setError(
        'Missing Firebase config — rebuild the frontend with your Firebase Web app keys.'
      );
      return;
    }
    setBusy(true);
    try {
      await fbSendPasswordReset(email.trim());
      setInfo(RESET_SENT_INFO);
    } catch (err) {
      if (err?.code === 'auth/user-not-found') {
        // Same message either way: don't reveal whether the email exists.
        setInfo(RESET_SENT_INFO);
      } else {
        setError(fbErrorMessage(err));
      }
    } finally {
      setBusy(false);
    }
  };

  const toReset = () => {
    setView('reset');
    setError(null);
    setInfo(null);
  };

  const toAuth = () => {
    setView('auth');
    setError(null);
    setInfo(null);
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-label={
          view === 'reset'
            ? 'Reset password'
            : mode === 'login'
              ? 'Sign in'
              : 'Create account'
        }
        onClick={(e) => e.stopPropagation()}
      >
        {view === 'reset' ? (
          <>
            <h3 className="modal-title">Reset password</h3>
            <p className="modal-hint">
              Enter your account email and we&apos;ll send a reset link.
            </p>
            {!FIREBASE_CONFIGURED && (
              <p className="modal-error">
                Missing VITE_FIREBASE_* build config — rebuild the frontend with your
                Firebase Web app keys.
              </p>
            )}
            <form onSubmit={submitReset} className="modal-form">
              <label>
                Email
                <input
                  type="email"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  autoComplete="email"
                  placeholder="you@example.com"
                  required
                />
              </label>
              {info && <p className="modal-info">{info}</p>}
              {error && <p className="modal-error">{error}</p>}
              <div className="modal-actions">
                <button type="button" className="modal-cancel" onClick={toAuth}>
                  Back to sign in
                </button>
                <button type="submit" className="modal-submit" disabled={busy || !FIREBASE_CONFIGURED}>
                  {busy ? '…' : 'Send reset link'}
                </button>
              </div>
            </form>
          </>
        ) : (
          <>
            <div className="modal-tabs" role="tablist">
              <button
                type="button"
                className={mode === 'login' ? 'modal-tab active' : 'modal-tab'}
                onClick={() => { setMode('login'); setError(null); setInfo(null); }}
              >
                Sign in
              </button>
              <button
                type="button"
                className={mode === 'register' ? 'modal-tab active' : 'modal-tab'}
                onClick={() => { setMode('register'); setError(null); setInfo(null); }}
              >
                Register
              </button>
            </div>
            {!FIREBASE_CONFIGURED && (
              <p className="modal-error">
                Missing VITE_FIREBASE_* build config — rebuild the frontend with your
                Firebase Web app keys.
              </p>
            )}
            {notice && !info && !error && <p className="modal-info">{notice}</p>}
            <form onSubmit={submit} className="modal-form">
              <label>
                Email
                <input
                  type="email"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  autoComplete="email"
                  placeholder="you@example.com"
                  required
                />
              </label>
              <label>
                Password{mode === 'register' ? ' (6+ characters)' : ''}
                <input
                  type="password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  autoComplete={mode === 'login' ? 'current-password' : 'new-password'}
                  required
                />
              </label>
              {mode === 'login' && (
                <button type="button" className="modal-link" onClick={toReset}>
                  Forgot password?
                </button>
              )}
              {info && <p className="modal-info">{info}</p>}
              {error && <p className="modal-error">{error}</p>}
              <div className="modal-actions">
                <button type="button" className="modal-cancel" onClick={onClose}>
                  Cancel
                </button>
                <button type="submit" className="modal-submit" disabled={busy || !FIREBASE_CONFIGURED}>
                  {busy ? '…' : mode === 'login' ? 'Sign in' : 'Create account'}
                </button>
              </div>
            </form>
            {mode === 'login' && (
              <div className="modal-actions">
                <button type="button" className="modal-cancel" onClick={resend} disabled={busy || !FIREBASE_CONFIGURED}>
                  Resend verification email
                </button>
              </div>
            )}
          </>
        )}
      </div>
    </div>
  );
}
