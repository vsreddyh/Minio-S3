import React, { useEffect, useState } from 'react';
import { API_BASE_URL } from '../config';
import './Lightbox.css';

async function copyText(text) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to the legacy path.
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

export default function Lightbox({ img, liked, onToggleLike, onClose }) {
  const [copied, setCopied] = useState(false);
  const fileUrl = `${API_BASE_URL}/images/file/${encodeURIComponent(img.name)}`;
  const shareText = 'Check out this image';

  // Close on Escape; lock background scroll while open.
  useEffect(() => {
    const onKey = (e) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', onKey);
    const prev = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.removeEventListener('keydown', onKey);
      document.body.style.overflow = prev;
    };
  }, [onClose]);

  const handleCopy = async () => {
    if (await copyText(fileUrl)) {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    }
  };

  const canNativeShare =
    typeof navigator !== 'undefined' && typeof navigator.share === 'function';
  const handleNativeShare = () => {
    navigator
      .share({ title: 'Gallery image', text: shareText, url: fileUrl })
      .catch(() => {});
  };

  const xUrl = `https://twitter.com/intent/tweet?text=${encodeURIComponent(shareText)}&url=${encodeURIComponent(fileUrl)}`;
  const waUrl = `https://wa.me/?text=${encodeURIComponent(`${shareText} ${fileUrl}`)}`;

  return (
    <div
      className="lightbox-backdrop"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      aria-label={img.alt || img.name || 'Image preview'}
    >
      <div className="lightbox" onClick={(e) => e.stopPropagation()}>
        <button type="button" className="lightbox-close" onClick={onClose} aria-label="Close preview">
          ×
        </button>
        <picture>
          {img.variant_url && (
            <source srcSet={img.variant_url} type="image/webp" />
          )}
          <img
            src={img.object_url}
            alt={img.alt || img.name || 'image'}
            className="lightbox-img"
          />
        </picture>
        <div className="lightbox-bar">
          <button
            type="button"
            className={liked ? 'like-btn liked' : 'like-btn lightbox-like'}
            aria-pressed={liked}
            aria-label={liked ? `Unlike ${img.name}` : `Like ${img.name}`}
            onClick={() => onToggleLike(img)}
          >
            <span aria-hidden="true" className="like-heart">{liked ? '♥' : '♡'}</span>
            <span className="like-count">{img.likes || 0}</span>
          </button>
          <div className="lightbox-share" role="group" aria-label="Share this image">
            <button type="button" className="share-btn" onClick={handleCopy}>
              {copied ? 'Copied!' : 'Copy link'}
            </button>
            {canNativeShare && (
              <button type="button" className="share-btn" onClick={handleNativeShare}>
                Share…
              </button>
            )}
            <a className="share-btn" href={xUrl} target="_blank" rel="noopener noreferrer">
              X
            </a>
            <a className="share-btn" href={waUrl} target="_blank" rel="noopener noreferrer">
              WhatsApp
            </a>
          </div>
        </div>
      </div>
    </div>
  );
}
