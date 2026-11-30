
import { useRef, useState } from 'react'
import './App.css'
import Header from './components/Header'
import MasonryGrid from './components/MasonryGrid'
import AuthModal from './components/AuthModal'
import { TOKEN_KEY, USER_KEY } from './components/MasonryGrid'

const loadAuth = () => {
  try {
    if (typeof localStorage === 'undefined') return null;
    const token = localStorage.getItem(TOKEN_KEY);
    const username = localStorage.getItem(USER_KEY);
    if (token && username) return { username, token };
  } catch {
    // Corrupt storage: start signed out.
  }
  return null;
};

function App() {
  const masonryRef = useRef(null);
  const [auth, setAuth] = useState(loadAuth);
  const [showAuth, setShowAuth] = useState(false);

  const handleImageUploaded = () => {
    // Refresh the masonry grid when a new image is uploaded
    if (masonryRef.current && masonryRef.current.refreshImages) {
      masonryRef.current.refreshImages();
    }
  };

  const handleAuth = ({ username, token }) => {
    try {
      localStorage.setItem(TOKEN_KEY, token);
      localStorage.setItem(USER_KEY, username);
    } catch {
      // Private mode: session-only auth still works for this page-load.
    }
    setAuth({ username, token });
    setShowAuth(false);
  };

  const handleSignOut = () => {
    try {
      localStorage.removeItem(TOKEN_KEY);
      localStorage.removeItem(USER_KEY);
    } catch {
      // Ignore storage errors on sign-out.
    }
    setAuth(null);
  };

  const handleAuthExpired = () => {
    // Dead token (expired, revoked, or rotated server-side): drop it so
    // the header stops claiming a session, then prompt a fresh sign-in.
    handleSignOut();
    setShowAuth(true);
  };

  return (
    <div className="app">
      <Header
        onImageUploaded={handleImageUploaded}
        user={auth ? auth.username : null}
        onSignInClick={() => setShowAuth(true)}
        onSignOut={handleSignOut}
      />
      <main className="main-content">
        <MasonryGrid
          ref={masonryRef}
          token={auth ? auth.token : null}
          username={auth ? auth.username : null}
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
