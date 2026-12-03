package dashboard

import (
	"context"
	"crypto/subtle"
	"errors"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

type backendLifecycle struct {
	mu                                 sync.Mutex
	cancel                             context.CancelFunc
	done                               chan struct{}
	running, stopping, callbacksClosed bool
	requests, callbacks, children      sync.WaitGroup
	unlock                             func()
	callbackURL                        string
}

// NewBackend initializes the existing engine without opening a listener.
// callbackURL is a loopback mount served by CallbackHandler, not a public UI.
func NewBackend(config Config, callbackURL string) (*Server, error) {
	u, err := url.Parse(callbackURL)
	if err != nil || u.Scheme != "http" || u.Hostname() != "127.0.0.1" || u.Port() == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || strings.HasSuffix(u.Path, "/") {
		return nil, errors.New("backend_callback_url_invalid")
	}
	s, err := newServer(config)
	if err != nil {
		return nil, err
	}
	if err = s.acquireBackendOwner(); err != nil {
		return nil, err
	}
	s.backend.callbackURL = callbackURL
	return s, nil
}

func (s *Server) acquireBackendOwner() error {
	if err := os.MkdirAll(s.config.Dir, 0700); err != nil {
		return err
	}
	unlock, err := lockWorkbenchScheduler(filepath.Join(s.config.Dir, ".apple-backend-owner.lock"))
	if err != nil {
		return errors.New("apple_backend_owner_busy")
	}
	s.backend = &backendLifecycle{unlock: unlock, done: make(chan struct{})}
	return nil
}

// BackendHandler must be wrapped by the host's authentication and CSRF checks.
// Mount with http.StripPrefix; it accepts /api/* only and never serves token HTML.
func (s *Server) BackendHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/api/") || strings.HasPrefix(r.URL.Path, "/api/mail-bridge/") || strings.HasSuffix(r.URL.Path, "/handoff") {
			http.NotFound(w, r)
			return
		}
		if !s.beginBackendRequest(false) {
			http.Error(w, "apple_backend_stopping", http.StatusServiceUnavailable)
			return
		}
		defer s.backend.requests.Done()
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		s.serveAPI(w, r)
	})
}

// CallbackHandler accepts only the private runner handoff with this owner's token.
func (s *Server) CallbackHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		u, _ := url.Parse(s.URL())
		id := strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, "/api/register/"), "/handoff")
		if r.Method != "POST" || r.URL.Path != "/api/register/"+id+"/handoff" || !registerIDPattern.MatchString(id) || r.Host != u.Host || r.Header.Get("Origin") != "" || subtle.ConstantTimeCompare([]byte(r.Header.Get("X-App-Token")), []byte(s.token)) != 1 {
			http.Error(w, "backend_callback_forbidden", http.StatusForbidden)
			return
		}
		if !s.beginBackendRequest(true) {
			http.Error(w, "apple_backend_stopping", http.StatusServiceUnavailable)
			return
		}
		defer s.backend.callbacks.Done()
		s.serveAPI(w, r)
	})
}

func (s *Server) beginBackendRequest(callback bool) bool {
	b := s.backend
	b.mu.Lock()
	defer b.mu.Unlock()
	if callback {
		if b.callbacksClosed {
			return false
		}
		b.callbacks.Add(1)
	} else {
		if b.stopping {
			return false
		}
		b.requests.Add(1)
	}
	return true
}

// RunBackend is a single-use lifecycle. Cancellation stops admission and waits
// for existing runner processes and their callbacks before releasing ownership.
func (s *Server) RunBackend(ctx context.Context) error {
	b := s.backend
	b.mu.Lock()
	if b.running || b.stopping {
		b.mu.Unlock()
		return errors.New("apple_backend_already_started_or_closed")
	}
	ctx, b.cancel = context.WithCancel(ctx)
	b.running = true
	b.mu.Unlock()
	var background sync.WaitGroup
	start := func(fn func(context.Context)) { background.Add(1); go func() { defer background.Done(); fn(ctx) }() }
	start(s.maintainWorkbench)
	if !s.config.ManualStart {
		if s.listener == nil {
			s.Bootstrap(ctx, "", "")
		}
		start(s.maintainRegistrations)
		start(s.maintainCNFamily)
	}
	<-ctx.Done()
	b.mu.Lock()
	b.stopping = true
	b.mu.Unlock()
	background.Wait()
	s.drainBackend()
	return nil
}

func (s *Server) drainBackend() {
	b := s.backend
	b.requests.Wait()
	b.children.Wait()
	b.mu.Lock()
	b.callbacksClosed = true
	b.mu.Unlock()
	b.callbacks.Wait()
	b.unlock()
	close(b.done)
}

// CloseBackend never releases the owner lock on timeout while a runner is live.
// The host must keep CallbackHandler available until this returns nil.
func (s *Server) CloseBackend(ctx context.Context) error {
	b := s.backend
	b.mu.Lock()
	if !b.running && !b.stopping {
		b.stopping = true
		b.mu.Unlock()
		go s.drainBackend()
	} else {
		if b.cancel != nil {
			b.cancel()
		}
		b.mu.Unlock()
	}
	select {
	case <-b.done:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (s *Server) trackRunner(wait func()) {
	if s.backend == nil {
		go wait()
		return
	}
	s.backend.children.Add(1)
	go func() { defer s.backend.children.Done(); wait() }()
}
