import React, {useEffect, useState, useRef, useImperativeHandle, forwardRef} from 'react';
import Masonry from 'react-masonry-css';
import { API_BASE_URL } from '../config';
import './MasonryGrid.css';

const MasonryGrid = forwardRef((props, ref) => {
  const [images, setImages] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  // Images already counted this page-load: the beacon fires once per image
  // per load, so scrolling back and forth can't inflate views (the backend
  // cooldown window is only a backstop against refresh-spam).
  const viewedRef = useRef(new Set());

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
    <Masonry
      breakpointCols={breakpointCols}
      className="masonry-grid"
      columnClassName="masonry-grid_column"
    >
      {images.map((img, idx) => (
        <div key={idx} className="masonry-item masonry-view" data-name={img.name}>
          <img
            src={img.object_url}
            alt={img.alt || img.name || `image-${idx}`}
            loading="lazy"
            className="masonry-img"
          />
        </div>
      ))}
    </Masonry>
  );
});

export default MasonryGrid;
