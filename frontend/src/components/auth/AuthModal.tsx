import React, { useState, useEffect } from 'react';
import { X, Scale, AlertCircle, User, Lock, Mail } from 'lucide-react';
import { loginUser, registerUser, googleAuth, fetchAuthConfig } from '../../lib/api';
import { User as UserType } from '../../types';

interface AuthModalProps {
  isOpen: boolean;
  onClose: () => void;
  onAuthSuccess: (user: UserType) => void;
}

const loadGoogleScript = (): Promise<void> => {
  return new Promise((resolve, reject) => {
    if ((window as any).google?.accounts?.oauth2) {
      resolve();
      return;
    }
    const existing = document.querySelector('script[src="https://accounts.google.com/gsi/client"]');
    if (existing) {
      existing.addEventListener('load', () => resolve(), { once: true });
      existing.addEventListener('error', () => reject(new Error('Failed to load Google Sign-In script.')), { once: true });
      // Fallback poll in case load already fired before listener attached
      const timer = setInterval(() => {
        if ((window as any).google?.accounts?.oauth2) {
          clearInterval(timer);
          resolve();
        }
      }, 100);
      setTimeout(() => {
        clearInterval(timer);
        if ((window as any).google?.accounts?.oauth2) resolve();
        else reject(new Error('Google Sign-In timed out loading.'));
      }, 5000);
      return;
    }
    const script = document.createElement('script');
    script.src = 'https://accounts.google.com/gsi/client';
    script.async = true;
    script.defer = true;
    script.onload = () => resolve();
    script.onerror = () => reject(new Error('Failed to load Google Sign-In script.'));
    document.head.appendChild(script);
  });
};

export const AuthModal: React.FC<AuthModalProps> = ({ isOpen, onClose, onAuthSuccess }) => {
  const [mode, setMode] = useState<'login' | 'register'>('login');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [fullName, setFullName] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [googleClientId, setGoogleClientId] = useState<string>(
    () => (import.meta as any).env?.VITE_GOOGLE_CLIENT_ID || ''
  );

  useEffect(() => {
    if (!isOpen) return;
    let mounted = true;
    fetchAuthConfig().then((cfg) => {
      if (mounted && cfg.google_client_id) {
        setGoogleClientId(cfg.google_client_id);
      }
    });
    return () => {
      mounted = false;
    };
  }, [isOpen]);

  if (!isOpen) return null;

  const resetForm = () => {
    setEmail('');
    setPassword('');
    setFullName('');
    setError(null);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setIsLoading(true);

    try {
      const normalizedEmail = email.trim().toLowerCase();
      if (mode === 'login') {
        const res = await loginUser(normalizedEmail, password);
        onAuthSuccess(res.user);
        resetForm();
        onClose();
      } else {
        const res = await registerUser(normalizedEmail, password, fullName.trim() || undefined);
        onAuthSuccess(res.user);
        resetForm();
        onClose();
      }
    } catch (err: any) {
      setError(err.message || 'Authentication failed. Please try again.');
    } finally {
      setIsLoading(false);
    }
  };

  const handleGoogleSignIn = async () => {
    setError(null);
    setIsLoading(true);
    try {
      let clientId = googleClientId;
      if (!clientId) {
        const cfg = await fetchAuthConfig();
        clientId = cfg.google_client_id || '';
        if (clientId) setGoogleClientId(clientId);
      }

      if (!clientId) {
        setError(
          'Google Sign-In is not configured yet (missing GOOGLE_CLIENT_ID on server). Please create an account or sign in using your email below.'
        );
        setIsLoading(false);
        return;
      }

      await loadGoogleScript();
      const googleOAuth2 = (window as any).google?.accounts?.oauth2;
      if (!googleOAuth2) {
        throw new Error('Google Sign-In SDK did not initialize. Please disable any script blocker or use email sign-in.');
      }

      const tokenClient = googleOAuth2.initTokenClient({
        client_id: clientId,
        scope: 'openid email profile',
        callback: async (tokenResponse: { access_token?: string; error?: string; error_description?: string }) => {
          if (tokenResponse.error || !tokenResponse.access_token) {
            setError(tokenResponse.error_description || 'Google sign-in was cancelled or failed.');
            setIsLoading(false);
            return;
          }
          try {
            const res = await googleAuth({ access_token: tokenResponse.access_token });
            onAuthSuccess(res.user);
            resetForm();
            onClose();
          } catch (err: any) {
            setError(err.message || 'Google sign-in could not be completed.');
          } finally {
            setIsLoading(false);
          }
        },
        error_callback: (err: { type?: string; message?: string }) => {
          setIsLoading(false);
          if (err?.type === 'popup_closed') {
            setError('Google sign-in window was closed before completing.');
          } else if (err?.type === 'popup_failed_to_open') {
            setError('Google sign-in popup was blocked by your browser. Please allow popups and try again.');
          } else {
            setError(err?.message || 'Google sign-in could not be started.');
          }
        },
      });

      tokenClient.requestAccessToken({ prompt: 'select_account' });
    } catch (err: any) {
      setError(err.message || 'Google sign-in could not be completed.');
      setIsLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 bg-black/60 dark:bg-black/75 backdrop-blur-xs z-50 flex items-center justify-center p-4 animate-in fade-in duration-150">
      <div className="bg-white dark:bg-[#121316] text-neutral-900 dark:text-neutral-100 border border-neutral-200 dark:border-[#27272a] rounded-xl w-full max-w-md p-6 sm:p-7 shadow-2xl relative">
        {/* Close Button */}
        <button
          onClick={onClose}
          className="absolute top-4 right-4 text-neutral-400 hover:text-neutral-700 dark:hover:text-white p-1 rounded-md transition"
          title="Close"
        >
          <X className="w-5 h-5" />
        </button>

        {/* Brand Header */}
        <div className="text-center mb-6">
          <div className="w-10 h-10 rounded-lg bg-neutral-900 dark:bg-neutral-800 border border-neutral-800 dark:border-neutral-700 flex items-center justify-center mx-auto mb-3 text-white">
            <Scale className="w-5 h-5" />
          </div>
          <h3 className="font-serif font-bold text-xl text-neutral-950 dark:text-white tracking-tight">
            {mode === 'login' ? 'Sign in to ContractIQ' : 'Create your ContractIQ Account'}
          </h3>
          <p className="text-xs text-neutral-500 dark:text-neutral-400 mt-1">
            Enterprise legal risk intelligence & compliance analysis
          </p>
        </div>

        {/* Tab switch */}
        <div className="flex rounded-lg bg-neutral-100 dark:bg-[#18191e] border border-neutral-200 dark:border-[#27272a] p-1 mb-5 text-xs font-medium">
          <button
            type="button"
            onClick={() => { setMode('login'); setError(null); }}
            className={`flex-1 py-1.5 rounded-md transition ${
              mode === 'login' ? 'bg-white dark:bg-neutral-800 text-neutral-950 dark:text-white shadow-xs' : 'text-neutral-500 dark:text-neutral-400 hover:text-neutral-900 dark:hover:text-white'
            }`}
          >
            Sign In
          </button>
          <button
            type="button"
            onClick={() => { setMode('register'); setError(null); }}
            className={`flex-1 py-1.5 rounded-md transition ${
              mode === 'register' ? 'bg-white dark:bg-neutral-800 text-neutral-950 dark:text-white shadow-xs' : 'text-neutral-500 dark:text-neutral-400 hover:text-neutral-900 dark:hover:text-white'
            }`}
          >
            Create Account
          </button>
        </div>

        {/* Error notification */}
        {error && (
          <div className="mb-4 p-3 bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-900/60 rounded-md flex items-center space-x-2 text-xs text-red-700 dark:text-red-300">
            <AlertCircle className="w-4 h-4 shrink-0 text-red-500 dark:text-red-400" />
            <span>{error}</span>
          </div>
        )}

        {/* Google Auth Button */}
        <button
          type="button"
          onClick={handleGoogleSignIn}
          disabled={isLoading}
          className="w-full flex items-center justify-center space-x-2.5 bg-neutral-50 dark:bg-neutral-800 hover:bg-neutral-100 dark:hover:bg-neutral-700 text-neutral-800 dark:text-neutral-100 border border-neutral-300 dark:border-neutral-700 py-2.5 px-4 rounded-lg text-xs font-semibold transition shadow-xs cursor-pointer disabled:opacity-50 mb-4"
        >
          <svg className="w-4 h-4" viewBox="0 0 24 24">
            <path
              fill="#4285F4"
              d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z"
            />
            <path
              fill="#34A853"
              d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"
            />
            <path
              fill="#FBBC05"
              d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.06H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.94l2.85-2.22.81-.63z"
            />
            <path
              fill="#EA4335"
              d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.06l3.66 2.84c.87-2.6 3.3-4.52 6.16-4.52z"
            />
          </svg>
          <span>Continue with Google</span>
        </button>

        <div className="flex items-center my-4">
          <div className="flex-1 border-t border-neutral-200 dark:border-[#27272a]"></div>
          <span className="px-3 text-[11px] text-neutral-500 uppercase font-mono">or email</span>
          <div className="flex-1 border-t border-neutral-200 dark:border-[#27272a]"></div>
        </div>

        {/* Email & Password Form */}
        <form onSubmit={handleSubmit} className="space-y-3.5">
          {mode === 'register' && (
            <div>
              <label className="block text-[11px] font-medium text-neutral-700 dark:text-neutral-300 mb-1">
                Full Name
              </label>
              <div className="relative">
                <User className="w-4 h-4 text-neutral-400 dark:text-neutral-500 absolute left-3 top-1/2 -translate-y-1/2" />
                <input
                  type="text"
                  required
                  value={fullName}
                  onChange={(e) => setFullName(e.target.value)}
                  placeholder="e.g. Adv. Priya Sharma"
                  className="w-full bg-neutral-50 dark:bg-[#18191e] border border-neutral-300 dark:border-[#27272a] rounded-lg pl-9 pr-3 py-2 text-xs text-neutral-900 dark:text-white placeholder-neutral-400 dark:placeholder-neutral-500 focus:outline-none focus:border-neutral-500 dark:focus:border-neutral-400"
                />
              </div>
            </div>
          )}

          <div>
            <label className="block text-[11px] font-medium text-neutral-700 dark:text-neutral-300 mb-1">
              Work Email
            </label>
            <div className="relative">
              <Mail className="w-4 h-4 text-neutral-400 dark:text-neutral-500 absolute left-3 top-1/2 -translate-y-1/2" />
              <input
                type="email"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="name@firm.com"
                className="w-full bg-neutral-50 dark:bg-[#18191e] border border-neutral-300 dark:border-[#27272a] rounded-lg pl-9 pr-3 py-2 text-xs text-neutral-900 dark:text-white placeholder-neutral-400 dark:placeholder-neutral-500 focus:outline-none focus:border-neutral-500 dark:focus:border-neutral-400"
              />
            </div>
          </div>

          <div>
            <label className="block text-[11px] font-medium text-neutral-700 dark:text-neutral-300 mb-1">
              Password
            </label>
            <div className="relative">
              <Lock className="w-4 h-4 text-neutral-400 dark:text-neutral-500 absolute left-3 top-1/2 -translate-y-1/2" />
              <input
                type="password"
                required
                minLength={6}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="••••••••"
                className="w-full bg-neutral-50 dark:bg-[#18191e] border border-neutral-300 dark:border-[#27272a] rounded-lg pl-9 pr-3 py-2 text-xs text-neutral-900 dark:text-white placeholder-neutral-400 dark:placeholder-neutral-500 focus:outline-none focus:border-neutral-500 dark:focus:border-neutral-400"
              />
            </div>
          </div>

          <button
            type="submit"
            disabled={isLoading}
            className="w-full bg-neutral-950 dark:bg-white hover:bg-neutral-800 dark:hover:bg-neutral-200 text-white dark:text-neutral-900 font-semibold py-2.5 px-4 rounded-lg text-xs transition shadow-sm cursor-pointer disabled:opacity-50 mt-2"
          >
            {isLoading ? 'Processing...' : mode === 'login' ? 'Sign In to Workspace' : 'Create Account'}
          </button>
        </form>
      </div>
    </div>
  );
};

