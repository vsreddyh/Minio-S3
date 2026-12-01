import React, {useEffect, useMemo, useState, useRef, useImperativeHandle, forwardRef} from 'react';
import Masonry from 'react-masonry-css';
import { API_BASE_URL } from '../config';
import Lightbox from './Lightbox';
import './MasonryGrid.css';

// localStorage keys for the signed-in viewer (per-user liked sets + bearer
// token). Anonymous viewers store nothing: the heart button sends
// them to sign-in instead of toggling.
// Firebase ID tokens are short-lived and refreshed by the SDK — the
// gallery asks for a fresh one per like via getToken(), nothing stored.
export const TOKEN_KEY = 'minios3:token';
export const USER_KEY = 'minios3:user';

const likedKeyFor = (userEmail) => `minios3:liked:${userEmail || 'anon'}`;

const loadLiked = (username) => {
  const key = likedKeyFor(username);
  try {
    if (typeof localStorage === 'undefined') return new Set();
    const raw = localStorage.getItem(key);
    if (raw) {
      const arr = JSON.parse(raw);
      if (Array.isArray(arr)) {
        return new Set(arr.filter((x) => typeof x === 'string' && x));
      }
    }
    // One-time carry-over from the pre-auth global key: parse and persist
    // to this account first, and only then delete the legacy key — a
    // corrupt legacy value or a failed write must not destroy hearts.
    if (username) {
      const legacy = localStorage.getItem('minios3:liked');
      if (legacy) {
        try {
          const arr = JSON.parse(legacy);
          if (Array.isArray(arr)) {
            const carried = new Set(arr.filter((x) => typeof x === 'string' && x));
            localStorage.setItem(key, JSON.stringify([...carried]));
            localStorage.removeItem('minios3:liked');
            return carried;
          }
        } catch {
          // Corrupt legacy value or unwritable storage: leave everything
          // as-is and start this account fresh.
        }
      }
    }
  } catch {
    // Corrupt storage: start fresh.
  }
  return new Set();
};

const saveLiked = (username, liked) => {
  try {
    if (typeof localStorage === 'undefined') return;
    localStorage.setItem(likedKeyFor(username), JSON.stringify([...liked]));
  } catch {
    // Private mode / quota: hearts still work for this page-load.
  }
};

const MasonryGrid = forwardRef((props, ref) => {
  const { userEmail, hasSession, getToken, onRequireAuth, onAuthExpired, onUnverified } = props || {};
  // Back-compat for callers still passing legacy props.
  const username = userEmail || props.username || null;
  const token = props.token || null;
  const [images, setImages] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  // Images already counted this page-load: the beacon fires once per image
  // per load, so scrolling back and forth can't inflate views (the backend
  // cooldown window is only a backstop against refresh-spam).
  const viewedRef = useRef(new Set());
  // Viewer's liked names, persisted per user across reloads.
  const [likedSet, setLikedSet] = useState(() => loadLiked(username));

  // Switching accounts swaps the liked set.
  useEffect(() => {
    setLikedSet(loadLiked(username));
  }, [username]);
  // Sort toggle: recent (newest first by createdAt) vs top (likes desc,
  // views break ties — a UI ordering, not the worker's decayed score).
  const [sortMode, setSortMode] = useState('recent');
  // In-flight like/unlike per image: ignores double-clicks while the
  // request runs so optimistic state can't race itself.
  const pendingRef = useRef(new Set());
  // Floating preview: image name, looked up live from `images` so the
  // like count never goes stale after a toggle.
  const [lightboxName, setLightboxName] = useState(null);
  const lightboxImg = lightboxName
    ? images.find((it) => it.name === lightboxName) || null
    : null;

  const fetchImages = async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch(`${API_BASE_URL}/images`);
      if (!res.ok) {
        if (res.status === 503) {
          throw new Error('Backend services not available');
        }
        throw new Error(`Server error: ${res.status}`);
      }
      const data = await res.json();
      setImages(data || []);
    } catch (err) {
      console.error('Failed to fetch images:', err);
      setError(err.message || 'Failed to load images');
      setImages([]);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchImages();
  }, []);

  // Count a real display (not a listing call): when a card first enters the
  // viewport, fire-and-forget a view beacon. Failures are swallowed — the
  // beacon must never break the gallery.
  useEffect(() => {
    if (images.length === 0) return;
    // Older/constrained browsers may lack IntersectionObserver: no beacon
    // then, and the gallery must keep working regardless.
    if (typeof IntersectionObserver === 'undefined') return;
    const seen = viewedRef.current;
    const sendView = (name) => {
      if (!name || seen.has(name)) return;
      seen.add(name);
      fetch(`${API_BASE_URL}/images/${encodeURIComponent(name)}/view`, {
        method: 'POST',
      }).catch(() => {});
    };
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            const name = entry.target.getAttribute('data-name');
            observer.unobserve(entry.target);
            sendView(name);
          }
        }
      },
      { rootMargin: '0px 0px -20% 0px' }
    );
    const nodes = document.querySelectorAll('.masonry-view[data-name]');
    nodes.forEach((node) => observer.observe(node));
    return () => observer.disconnect();
  }, [images]);

  useImperativeHandle(ref, () => ({
    refreshImages: fetchImages
  }));

  // Heart toggle with optimistic count; rolls back on API error and
  // reconciles with the server count on success. likedSet is only ever
  // touched through functional updates so concurrent toggles on other
  // cards can't be clobbered by a stale closure.
  const toggleLike = async (img) => {
    const name = img && img.name;
    if (!name || pendingRef.current.has(name)) return;
    const resolveToken = getToken
      ? () => getToken()
      : async () => token;
    if (!username && !token) {
      // No verified identity. A raw Firebase session (e.g. registered but
      // unverified — App maps those to null) means the verify hint, not a
      // bare sign-in: no token call, no optimistic flicker, session kept
      // for resend. Otherwise prompt sign-in.
      if (hasSession) {
        if (onUnverified) onUnverified();
        else if (onRequireAuth) onRequireAuth();
      } else if (onRequireAuth) {
        onRequireAuth();
      }
      return;
    }
    const wasLiked = likedSet.has(name);
    const delta = wasLiked ? -1 : 1;
    pendingRef.current.add(name);

    const applyLiked = (fn) => {
      setLikedSet((prev) => {
        const next = new Set(prev);
        fn(next);
        saveLiked(username, next);
        return next;
      });
    };
    applyLiked((next) => {
      if (wasLiked) {
        next.delete(name);
      } else {
        next.add(name);
      }
    });
    setImages((prev) =>
      prev.map((it) =>
        it.name === name
          ? { ...it, likes: Math.max(0, (it.likes || 0) + delta) }
          : it
      )
    );

    try {
      const freshToken = await resolveToken();
      if (!freshToken) {
        if (onRequireAuth) onRequireAuth();
        throw new Error('Signed out — please sign in again');
      }
      const res = await fetch(
        `${API_BASE_URL}/images/${encodeURIComponent(name)}/${wasLiked ? 'unlike' : 'like'}`,
        {
          method: 'POST',
          headers: { Authorization: `Bearer ${freshToken}` },
        }
      );
      if (res.status === 403) {
        // Valid token but unverified email: keep the Firebase session
        // (resend needs it) and surface the verify hint instead of
        // logging out into a bare sign-in form. Rollback below.
        if (onUnverified) onUnverified();
        else if (onRequireAuth) onRequireAuth();
        throw new Error('Email not verified, check your inbox');
      }
      if (res.status === 401) {
        // Expired or revoked token: clear the session, then prompt a
        // fresh sign-in. Rollback below restores the optimistic heart.
        if (onAuthExpired) onAuthExpired();
        throw new Error('Signed out — please sign in again');
      }
      if (!res.ok) throw new Error(`Like API error: ${res.status}`);
      const body = await res.json();
      if (body && typeof body.likes === 'number') {
        setImages((prev) =>
          prev.map((it) => (it.name === name ? { ...it, likes: body.likes } : it))
        );
      }
      if (body && typeof body.liked === 'boolean' && body.liked !== !wasLiked) {
        applyLiked((next) => {
          if (body.liked) {
            next.add(name);
          } else {
            next.delete(name);
          }
        });
      }
    } catch (err) {
      console.error('Failed to toggle like:', err);
      // Roll back only this card's bit; other cards' concurrent toggles
      // survive because the update is functional, not a stale snapshot.
      applyLiked((next) => {
        if (wasLiked) {
          next.add(name);
        } else {
          next.delete(name);
        }
      });
      setImages((prev) =>
        prev.map((it) =>
          it.name === name
            ? { ...it, likes: Math.max(0, (it.likes || 0) - delta) }
            : it
        )
      );
    } finally {
      pendingRef.current.delete(name);
    }
  };

  const visibleImages = useMemo(() => {
    const byLikes = (a, b) =>
      (b.likes || 0) - (a.likes || 0) || (b.views || 0) - (a.views || 0);
    if (sortMode === 'top') return [...images].sort(byLikes);
    // Recent = newest first by creation time, not backend fetch order
    // (the listing has no DB sort).
    return [...images].sort((a, b) => new Date(b.createdAt) - new Date(a.createdAt));
  }, [images, sortMode]);

  const breakpointCols = {
    default: 4,
    1100: 3,
    700: 2,
    500: 1
  };

  if (loading) return <div className="masonry-status">Loading images…</div>;
  
  if (error) return (
    <div className="masonry-status error">
      <p>Unable to load images</p>
      <small>{error}</small>
      <button onClick={fetchImages} className="retry-btn">Try Again</button>
    </div>
  );

  if (images.length === 0) return (
    <div className="masonry-status empty">
      <p>No images uploaded yet</p>
      <small>Click "Upload Image" to get started</small>
    </div>
  );

  return (
    <div className="gallery">
      <div className="gallery-toolbar" role="group" aria-label="Sort images">
        <button
          type="button"
          className={sortMode === 'recent' ? 'sort-btn active' : 'sort-btn'}
          aria-pressed={sortMode === 'recent'}
          onClick={() => setSortMode('recent')}
        >
          Recent
        </button>
        <button
          type="button"
          className={sortMode === 'top' ? 'sort-btn active' : 'sort-btn'}
          aria-pressed={sortMode === 'top'}
          onClick={() => setSortMode('top')}
        >
          Top
        </button>
      </div>
    <Masonry
      breakpointCols={breakpointCols}
      className="masonry-grid"
      columnClassName="masonry-grid_column"
    >
      {visibleImages.map((img, idx) => {
        const liked = likedSet.has(img.name);
        return (
        <div key={img.name || idx} className="masonry-item masonry-view" data-name={img.name} onClick={() => setLightboxName(img.name)} role="button" tabIndex={0} aria-label={`Open preview of ${img.alt || img.name || `image-${idx}`}`} onKeyDown={(e) => { if (e.target !== e.currentTarget) return; if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setLightboxName(img.name); } }}>
          <picture>
            {img.variant_url && (
              <source srcSet={img.variant_url} type="image/webp" />
            )}
            <img
              src={img.object_url}
              alt={img.alt || img.name || `image-${idx}`}
              loading="lazy"
              className="masonry-img"
            />
          </picture>
          <button
            type="button"
            className={liked ? 'like-btn liked' : 'like-btn'}
            aria-pressed={liked}
            aria-label={liked ? `Unlike ${img.name}` : `Like ${img.name}`}
            onClick={(e) => {
              e.stopPropagation();
              toggleLike(img);
            }}
          >
            <span aria-hidden="true" className="like-heart">{liked ? '♥' : '♡'}</span>
            <span className="like-count">{img.likes || 0}</span>
          </button>
        </div>
        );
      })}
    </Masonry>
      {lightboxImg && (
        <Lightbox
          img={lightboxImg}
          liked={likedSet.has(lightboxImg.name)}
          onToggleLike={toggleLike}
          onClose={() => setLightboxName(null)}
        />
      )}
    </div>
  );
});

export default MasonryGrid;
