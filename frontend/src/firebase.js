// Firebase client (email/password + verification email).
// Fill these at build time: VITE_FIREBASE_API_KEY, VITE_FIREBASE_AUTH_DOMAIN,
// VITE_FIREBASE_PROJECT_ID, VITE_FIREBASE_APP_ID (+ optional MEASUREMENT_ID).
import { initializeApp, getApps } from 'firebase/app';
import {
  getAuth,
  createUserWithEmailAndPassword,
  signInWithEmailAndPassword,
  sendEmailVerification,
  sendPasswordResetEmail,
  signOut as fbSignOut,
  onAuthStateChanged,
} from 'firebase/auth';

const config = {
  apiKey: import.meta.env.VITE_FIREBASE_API_KEY || '',
  authDomain: import.meta.env.VITE_FIREBASE_AUTH_DOMAIN || '',
  projectId: import.meta.env.VITE_FIREBASE_PROJECT_ID || '',
  appId: import.meta.env.VITE_FIREBASE_APP_ID || '',
};

export const FIREBASE_CONFIGURED = Boolean(
  config.apiKey && config.authDomain && config.projectId && config.appId
);

let app = null;
let auth = null;
if (FIREBASE_CONFIGURED) {
  app = getApps().length ? getApps()[0] : initializeApp(config);
  auth = getAuth(app);
}

export async function fbRegister(email, password) {
  const cred = await createUserWithEmailAndPassword(auth, email, password);
  try {
    await sendEmailVerification(cred.user);
  } catch {
    // Non-fatal: user can resend from the modal.
  }
  return cred.user;
}

export async function fbLogin(email, password) {
  const cred = await signInWithEmailAndPassword(auth, email, password);
  await cred.user.reload();
  return cred.user;
}

export async function fbResendVerification() {
  if (!auth?.currentUser)
    throw new Error('Sign in first, then resend the verification email.');
  await sendEmailVerification(auth.currentUser);
}

export async function fbSendPasswordReset(email) {
  await sendPasswordResetEmail(auth, email);
}

export async function fbLogout() {
  if (auth) await fbSignOut(auth);
}

export async function fbIdToken(force = false) {
  if (!auth?.currentUser) return null;
  return auth.currentUser.getIdToken(force);
}

export function fbOnAuth(cb) {
  if (!auth) return () => {};
  return onAuthStateChanged(auth, cb);
}

export function fbErrorMessage(err) {
  const code = err?.code || '';
  if (code === 'auth/email-already-in-use') return 'Email is already registered';
  if (code === 'auth/invalid-credential' || code === 'auth/wrong-password')
    return 'Invalid email or password';
  if (code === 'auth/user-not-found') return 'Invalid email or password';
  if (code === 'auth/weak-password') return 'Password is too weak (6+ characters)';
  if (code === 'auth/invalid-email') return 'Enter a valid email address';
  if (code === 'auth/too-many-requests') return 'Too many attempts, try again later';
  return err?.message || 'Sign-in failed';
}
