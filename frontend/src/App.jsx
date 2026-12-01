import { useEffect, useRef, useState } from 'react'
import './App.css'
import Header from './components/Header'
import MasonryGrid from './components/MasonryGrid'
import AuthModal from './components/AuthModal'
import { fbOnAuth, fbLogout, fbIdToken, FIREBASE_CONFIGURED } from './firebase'

function App() {
  const masonryRef = useRef(null);
  const [userEmail, setUserEmail] = useState(null);
  const [hasSession, setHasSession] = useState(false);
  const [showAuth, setShowAuth] = useState(false);
  const [authNotice, setAuthNotice] = useState(null);

  useEffect(() => {
    if (!FIREBASE_CONFIGURED) return;
    return fbOnAuth((user) => {
      // userEmail = verified identity for likes/voters; hasSession tracks
      // the raw SDK session (unverified users keep one for resend).
      setHasSession(!!user);
      setUserEmail(user && user.emailVerified ? user.email : null);
    });
  }, []);

  const handleImageUploaded = () => {
    if (masonryRef.current && masonryRef.current.refreshImages) {
      masonryRef.current.refreshImages();
    }
  };

  const handleAuth = () => {
    setShowAuth(false);
    setAuthNotice(null);
  };

  const handleSignOut = async () => {
    try {
      await fbLogout();
    } finally {
      setHasSession(false);
      setUserEmail(null);
    }
  };

  const handleAuthExpired = async () => {
    // Expired/revoked token (401): drop the Firebase session so the next
    // sign-in starts clean, then prompt a fresh sign-in.
    try {
      await fbLogout();
    } finally {
      setHasSession(false);
      setUserEmail(null);
      setAuthNotice(null);
      setShowAuth(true);
    }
  };

  const handleUnverified = () => {
    // Valid token but unverified email (403): keep the Firebase session
    // (resend needs it) and open sign-in with the verify hint shown.
    setAuthNotice('Email not verified — click the link in your inbox, then retry.');
    setShowAuth(true);
  };

  const handleCloseAuth = () => {
    setShowAuth(false);
    setAuthNotice(null);
  };

  return (
    <div className="app">
      <Header
        onImageUploaded={handleImageUploaded}
        user={userEmail}
        onSignInClick={() => setShowAuth(true)}
        onSignOut={handleSignOut}
      />
      <main className="main-content">
        <MasonryGrid
          ref={masonryRef}
          userEmail={userEmail}
          hasSession={hasSession}
          getToken={fbIdToken}
          onRequireAuth={() => setShowAuth(true)}
          onAuthExpired={handleAuthExpired}
          onUnverified={handleUnverified}
        />
      </main>
      {showAuth && (
        <AuthModal onClose={handleCloseAuth} onAuth={handleAuth} notice={authNotice} />
      )}
    </div>
  )
}

export default App
