import { useEffect, useRef, useState } from 'react'
import './App.css'
import Header from './components/Header'
import MasonryGrid from './components/MasonryGrid'
import AuthModal from './components/AuthModal'
import { fbOnAuth, fbLogout, fbIdToken, FIREBASE_CONFIGURED } from './firebase'

function App() {
  const masonryRef = useRef(null);
  const [userEmail, setUserEmail] = useState(null);
  const [showAuth, setShowAuth] = useState(false);

  useEffect(() => {
    if (!FIREBASE_CONFIGURED) return;
    return fbOnAuth((user) => {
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
  };

  const handleSignOut = async () => {
    try {
      await fbLogout();
    } finally {
      setUserEmail(null);
    }
  };

  const handleAuthExpired = () => {
    setUserEmail(null);
    setShowAuth(true);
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
          getToken={fbIdToken}
          onRequireAuth={() => setShowAuth(true)}
          onAuthExpired={handleAuthExpired}
        />
      </main>
      {showAuth && (
        <AuthModal onClose={() => setShowAuth(false)} onAuth={handleAuth} />
      )}
    </div>
  )
}

export default App
