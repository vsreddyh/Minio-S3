import React, { useState } from 'react';
import UploadModal from './UploadModal';
import './Header.css';

export default function Header({ onImageUploaded, user, onSignInClick, onSignOut }) {
  const [showUploadModal, setShowUploadModal] = useState(false);

  const handleUploadSuccess = (newImage) => {
    setShowUploadModal(false);
    if (onImageUploaded) {
      onImageUploaded(newImage);
    }
  };

  return (
    <>
      <header className="app-header">
        <div className="header-content">
          <h1 className="site-title">Gallery</h1>
          <div className="header-actions">
            {user ? (
              <>
                <span className="header-user" title="Signed in">
                  {user}
                </span>
                <button className="auth-btn" onClick={onSignOut}>
                  Sign out
                </button>
              </>
            ) : (
              <button className="auth-btn" onClick={onSignInClick}>
                Sign in
              </button>
            )}
            <button
              className="upload-btn"
              onClick={() => setShowUploadModal(true)}
            >
              Upload Image
            </button>
          </div>
        </div>
      </header>
      
      {showUploadModal && (
        <UploadModal 
          onClose={() => setShowUploadModal(false)}
          onUploadSuccess={handleUploadSuccess}
        />
      )}
    </>
  );
}