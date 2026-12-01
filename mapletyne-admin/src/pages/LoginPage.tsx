import React, { useState, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { api, ApiError } from '@/lib/api-client';
import { getApiBasePath } from '@/lib/base-path';
import { useTheme } from '@/lib/theme-provider';

interface AuthResponse {
  token?: string;
  access_token?: string;
  refresh_token?: string;
  user?: {
    id?: number | string;
    email?: string;
    name?: string;
    role?: string;
    roles?: string[];
  };
}

interface LoginPageProps {
  defaultMode?: 'login' | 'signup';
}

const APP_CATALOG = [
  { id: 'control_plane', name: 'Operations Console' },
  { id: 'cpo', name: 'CPO Portal' },
  { id: 'crm', name: 'CRM' },
  { id: 'data_studio', name: 'Data Studio' },
  { id: 'page_builder', name: 'Page Builder' },
  { id: 'driver_app', name: 'Driver App' },
  { id: 'infrastructure', name: 'Cluster Console' },
] as const;

type PlatformAppId = (typeof APP_CATALOG)[number]['id'];

export const LoginPage: React.FC<LoginPageProps> = ({ defaultMode = 'login' }) => {
  const navigate = useNavigate();
  const { branding } = useTheme();

  const initialParams = typeof window !== 'undefined' ? new URLSearchParams(window.location.search) : null;
  const queryMode = initialParams?.get('mode');
  const [mode, setMode] = useState<'login' | 'signup' | 'forgot'>(
    queryMode === 'signup' ? 'signup' : defaultMode
  );
  const [signupStep, setSignupStep] = useState<'details' | 'pending' | 'mfa'>('details');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [fullName, setFullName] = useState('');
  const [requestedApps, setRequestedApps] = useState<PlatformAppId[]>(['cpo']);
  const [mfaCode, setMfaCode] = useState('');
  const [mfaToken, setMfaToken] = useState('');
  const [mfaManualKey, setMfaManualKey] = useState('');
  const [otpAuthUri, setOtpAuthUri] = useState('');
  const [rememberMe, setRememberMe] = useState(true);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [successMsg, setSuccessMsg] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const activeLogo = branding.logo_data_uri || branding.logo_url || '';
  const orgName = branding.company_name || branding.app_title || 'Control Panel';

  const hasMinLength = password.length >= 8;
  const hasUppercase = /[A-Z]/.test(password);
  const hasNumber = /[0-9]/.test(password);
  const hasSpecial = /[^A-Za-z0-9]/.test(password);
  const strengthScore = [hasMinLength, hasUppercase, hasNumber, hasSpecial].filter(Boolean).length;

  const storeSessionAndEnter = (res: AuthResponse) => {
    const jwt = res.access_token || res.token;
    if (!jwt) return false;
    localStorage.setItem('mapletyne_admin_jwt', jwt);
    localStorage.setItem('opencpo_admin_jwt', jwt);
    if (res.refresh_token) {
      localStorage.setItem('opencpo_refresh_token', res.refresh_token);
      localStorage.setItem('mapletyne_refresh_token', res.refresh_token);
    }
    if (res.user) {
      localStorage.setItem('mapletyne_user', JSON.stringify(res.user));
      localStorage.setItem('opencpo_user', JSON.stringify(res.user));
    }
    navigate('/');
    return true;
  };

  // Seamless Single Sign-On exchange when an operator is already authenticated on the main portal
  useEffect(() => {
    let active = true;
    const trySsoExchange = async () => {
      try {
        const res = await fetch(`${getApiBasePath()}/admin/auth/sso-exchange`, {
          method: 'POST',
          credentials: 'include',
        });
        if (!res.ok || !active) return;
        const data = (await res.json()) as AuthResponse;
        if (active) storeSessionAndEnter(data);
      } catch {
        // Ignore when no unified cookie is active
      }
    };
    void trySsoExchange();
    return () => {
      active = false;
    };
  }, []);

  const resetMessages = () => {
    setErrorMsg(null);
    setSuccessMsg(null);
  };

  const toggleRequestedApp = (appId: PlatformAppId) => {
    setRequestedApps((prev) =>
      prev.includes(appId) ? prev.filter((id) => id !== appId) : [...prev, appId]
    );
  };

  const handleSignupRequest = async () => {
    if (!email || !fullName || !password) {
      setErrorMsg('Please complete all required fields.');
      return;
    }
    if (password.length < 8) {
      setErrorMsg('Password must be at least 8 characters long.');
      return;
    }
    if (requestedApps.length === 0) {
      setErrorMsg('Select at least one application you need access to.');
      return;
    }

    resetMessages();
    setLoading(true);
    try {
      const isDriverOnly = requestedApps.length === 1 && requestedApps[0] === 'driver_app';
      const res = await fetch('/api/v1/auth/signup-request', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          email,
          fullName,
          password,
          requestedApps,
          appContext: isDriverOnly ? 'driver_app' : 'cpo',
        }),
      });
      const data = await res.json();
      if (!res.ok || data.status === 'error') {
        throw new Error(data.message || 'Unable to submit access request.');
      }

      if (data.status === 'approved_driver' && data.mfaSetupToken) {
        setMfaToken(data.mfaSetupToken);
        setMfaManualKey(data.manualKey || '');
        setOtpAuthUri(data.otpAuthUri || '');
        setSignupStep('mfa');
        setSuccessMsg('Driver account created. Complete 2-step authenticator verification to continue.');
      } else {
        setSignupStep('pending');
        setSuccessMsg(
          data.message || 'Access request submitted. An administrator must approve your request within 15 minutes.'
        );
      }
    } catch (err: any) {
      setErrorMsg(err.message || 'Error submitting access request.');
    } finally {
      setLoading(false);
    }
  };

  const handleVerifyMfa = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!mfaCode || mfaCode.trim().length !== 6) {
      setErrorMsg('Enter the 6-digit code from your authenticator app.');
      return;
    }
    resetMessages();
    setLoading(true);
    try {
      const res = await fetch('/api/v1/auth/mfa/verify', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          code: mfaCode.trim(),
          mfaToken,
        }),
      });
      const data = await res.json();
      if (!res.ok || data.status === 'error') {
        throw new Error(data.message || 'Two-factor verification failed.');
      }
      if (requestedApps.length === 1 && requestedApps[0] === 'driver_app') {
        window.location.assign('/app/');
        return;
      }
      window.location.assign('/apps');
    } catch (err: any) {
      setErrorMsg(err.message || 'Unable to verify authenticator code.');
    } finally {
      setLoading(false);
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (mode === 'signup') {
      if (signupStep === 'details') {
        await handleSignupRequest();
      } else if (signupStep === 'mfa') {
        await handleVerifyMfa(e);
      }
      return;
    }

    resetMessages();
    setLoading(true);
    try {
      if (mode === 'login') {
        const res = await api.post<AuthResponse>('/admin/auth/login', {
          email,
          username: email,
          password,
        });
        if (!storeSessionAndEnter(res)) {
          setErrorMsg('Authentication succeeded but no token was received.');
        }
      } else if (mode === 'forgot') {
        const res = await fetch('/api/v1/auth/forgot-password', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ email }),
        });
        const data = await res.json();
        setSuccessMsg(data.message || 'Password recovery instructions sent.');
      }
    } catch (err: unknown) {
      if (err instanceof ApiError) {
        setErrorMsg(err.message || 'Invalid email or password.');
      } else {
        setErrorMsg('Authentication service unavailable. Please check your credentials.');
      }
    } finally {
      setLoading(false);
    }
  };

  const qrImageSrc = otpAuthUri
    ? `https://api.qrserver.com/v1/create-qr-code/?size=160x160&data=${encodeURIComponent(otpAuthUri)}`
    : '';

  return (
    <div className="min-h-screen w-[100vw] max-w-[100%] bg-[#0B1326] flex flex-col items-center justify-center p-6 font-body">
      <div className="w-[100%] max-w-md mb-4 flex items-center justify-between">
        <a
          href="/landing"
          style={{ padding: '0.5em 0.875em' }}
          className="min-h-[44px] inline-flex items-center gap-2 rounded-xl bg-[#101A33] hover:bg-[#162242] border border-white/[0.1] text-sm font-medium text-slate-200 transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-emerald-400"
        >
          <span>&larr; Back to {orgName}</span>
        </a>
      </div>

      <div className="glass-panel max-w-md w-full p-6 rounded-3xl border border-white/[0.12] bg-[#101A33]/95 space-y-4 shadow-2xl relative">
        {/* Centered Official Company Logo */}
        <div className="text-center space-y-2 pt-1">
          <div className="mx-auto flex items-center justify-center">
            {activeLogo ? (
              <img
                src={activeLogo}
                alt={orgName}
                data-testid="auth-centered-logo"
                className="h-14 max-w-[220px] object-contain mx-auto"
              />
            ) : (
              <div
                data-testid="auth-centered-logo"
                className="w-12 h-12 rounded-2xl bg-gradient-to-tr from-emerald-500 to-indigo-500 p-0.5 mx-auto shadow-lg shadow-emerald-500/20 flex items-center justify-center"
              >
                <div className="w-full h-full bg-[#0B1326] rounded-[14px] flex items-center justify-center">
                  <span className="material-symbols-outlined text-2xl text-emerald-400" aria-hidden="true">bolt</span>
                </div>
              </div>
            )}
          </div>

          <h1 className="text-lg font-bold text-white tracking-tight">
            {mode === 'login' && `Sign in to ${orgName}`}
            {mode === 'signup' && signupStep !== 'mfa' && 'Request Platform Account'}
            {mode === 'signup' && signupStep === 'mfa' && 'Set Up Two-Factor Authenticator'}
            {mode === 'forgot' && 'Reset Account Password'}
          </h1>
          <p className="text-xs text-slate-400">
            Single unified enterprise identity across all assigned applications
          </p>
        </div>

        {/* Mode Switcher Tabs (Sign In / Sign Up) */}
        {mode !== 'forgot' && signupStep !== 'mfa' && (
          <div className="grid grid-cols-2 gap-1.5 p-1 rounded-xl bg-[#0B1326] border border-white/[0.08]">
            <button
              type="button"
              onClick={() => { setMode('login'); setSignupStep('details'); resetMessages(); }}
              style={{ padding: '0.5em 0.75em' }}
              className={`rounded-lg text-xs font-semibold transition-colors cursor-pointer ${
                mode === 'login' ? 'bg-emerald-600 text-white shadow-sm' : 'text-slate-400 hover:text-white'
              }`}
            >
              Sign In
            </button>
            <button
              type="button"
              onClick={() => { setMode('signup'); setSignupStep('details'); resetMessages(); }}
              style={{ padding: '0.5em 0.75em' }}
              className={`rounded-lg text-xs font-semibold transition-colors cursor-pointer ${
                mode === 'signup' ? 'bg-indigo-600 text-white shadow-sm' : 'text-slate-400 hover:text-white'
              }`}
            >
              Sign Up
            </button>
          </div>
        )}

        {mode === 'forgot' && (
          <div className="flex items-center justify-between px-1">
            <span className="text-xs text-slate-300 font-medium">Account Recovery</span>
            <button
              type="button"
              onClick={() => { setMode('login'); resetMessages(); }}
              className="text-xs text-indigo-400 hover:text-indigo-300 underline cursor-pointer"
            >
              &larr; Back to Sign In
            </button>
          </div>
        )}

        {errorMsg && (
          <div id="error-banner" className="p-3 rounded-xl bg-rose-500/15 border border-rose-500/30 text-rose-300 text-xs flex items-center space-x-2">
            <span className="material-symbols-outlined text-base flex-shrink-0" aria-hidden="true">error</span>
            <span>{errorMsg}</span>
          </div>
        )}

        {successMsg && (
          <div className="p-3 rounded-xl bg-emerald-500/15 border border-emerald-500/30 text-emerald-300 text-xs flex items-center space-x-2">
            <span className="material-symbols-outlined text-base flex-shrink-0" aria-hidden="true">check_circle</span>
            <span>{successMsg}</span>
          </div>
        )}

        {mode === 'signup' && signupStep === 'pending' ? (
          <div className="space-y-4 py-2 text-center">
            <div className="p-4 rounded-2xl bg-[#0B1326] border border-amber-500/30 space-y-2">
              <span className="material-symbols-outlined text-3xl text-amber-400 mx-auto block" aria-hidden="true">verified_user</span>
              <div className="text-sm font-semibold text-white">Awaiting Administrator Approval</div>
              <p className="text-xs text-slate-300 leading-relaxed">
                Every Superadmin has been notified to review your request. For security, unapproved requests automatically expire after <strong>15 minutes</strong>.
              </p>
            </div>
            <button
              type="button"
              onClick={() => { setMode('login'); setSignupStep('details'); resetMessages(); }}
              style={{ padding: '0.625em 1.25em' }}
              className="w-full rounded-xl bg-white/[0.06] hover:bg-white/[0.1] text-slate-200 text-xs font-semibold cursor-pointer"
            >
              Return to Sign In
            </button>
          </div>
        ) : mode === 'signup' && signupStep === 'mfa' ? (
          <form onSubmit={handleVerifyMfa} className="space-y-4">
            <div className="p-4 rounded-2xl bg-[#0B1326] border border-indigo-500/30 text-center space-y-3">
              <p className="text-xs text-slate-300">
                Scan this code with your authenticator app, then enter the 6-digit verification code below.
              </p>
              {qrImageSrc && (
                <img
                  src={qrImageSrc}
                  alt="Authenticator QR Code"
                  className="mx-auto w-36 h-36 rounded-xl bg-white p-2"
                />
              )}
              {mfaManualKey && (
                <div className="text-xs font-mono text-indigo-300 break-all">
                  Setup Key: {mfaManualKey}
                </div>
              )}
            </div>

            <div className="space-y-1.5">
              <label className="text-xs text-slate-400 font-medium text-center block">
                6-Digit Authenticator Code
              </label>
              <input
                type="text"
                maxLength={6}
                value={mfaCode}
                onChange={(e) => setMfaCode(e.target.value.replace(/\D/g, ''))}
                placeholder="123456"
                autoFocus
                className="w-full text-center text-base tracking-[0.4em] font-mono py-2.5 bg-[#0B1326] border border-indigo-500/40 focus:border-indigo-400 rounded-xl text-white focus:outline-none"
                required
              />
            </div>

            <button
              type="submit"
              disabled={loading}
              style={{ padding: '0.625em 1.25em' }}
              className="w-full rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-bold flex items-center justify-center gap-2 disabled:opacity-50 cursor-pointer"
            >
              <span>{loading ? 'Verifying...' : 'Verify Two-Factor Code & Continue'}</span>
              <span className="material-symbols-outlined text-base" aria-hidden="true">arrow_forward</span>
            </button>
          </form>
        ) : (
          <form id="login-form" onSubmit={handleSubmit} className="space-y-3">
            {mode === 'signup' && (
              <>
                <div className="space-y-1">
                  <label className="text-xs text-slate-400 font-medium">Full Name</label>
                  <div className="relative">
                    <span className="material-symbols-outlined text-base text-slate-500 absolute left-3 top-1/2 -translate-y-1/2" aria-hidden="true">person</span>
                    <input
                      type="text"
                      value={fullName}
                      onChange={(e) => setFullName(e.target.value)}
                      placeholder="Full Name"
                      className="w-full pl-9 pr-3 py-2 bg-[#0B1326] border border-white/[0.08] focus:border-indigo-500/50 rounded-xl text-base text-slate-200 focus:outline-none"
                      required
                    />
                  </div>
                </div>

                <div className="space-y-1.5">
                  <label className="text-xs text-slate-400 font-medium">Applications Requested</label>
                  <div className="grid grid-cols-2 gap-1.5 p-2.5 rounded-xl bg-[#0B1326] border border-white/[0.08]">
                    {APP_CATALOG.map((app) => (
                      <label
                        key={app.id}
                        className="flex items-center space-x-2 text-xs text-slate-300 cursor-pointer py-1 px-1.5 rounded hover:bg-white/[0.04]"
                      >
                        <input
                          type="checkbox"
                          checked={requestedApps.includes(app.id)}
                          onChange={() => toggleRequestedApp(app.id)}
                          className="accent-emerald-500 rounded"
                        />
                        <span className="truncate">{app.name}</span>
                      </label>
                    ))}
                  </div>
                  <p className="text-xs text-slate-400">
                    Staff requests require administrator approval within 15 minutes; Driver App registration activates immediately with two-factor authentication.
                  </p>
                </div>
              </>
            )}

            <div className="space-y-1">
              <label className="text-xs text-slate-400 font-medium">Email Address</label>
              <div className="relative">
                <span className="material-symbols-outlined text-base text-slate-500 absolute left-3 top-1/2 -translate-y-1/2" aria-hidden="true">mail</span>
                <input
                  id="username"
                  name="username"
                  type="email"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  placeholder="operator@company.com"
                  className="w-full pl-9 pr-3 py-2 bg-[#0B1326] border border-white/[0.08] focus:border-indigo-500/50 rounded-xl text-base text-slate-200 focus:outline-none"
                  required
                />
              </div>
            </div>

            {mode !== 'forgot' && (
              <div className="space-y-1">
                <div className="flex items-center justify-between">
                  <label className="text-xs text-slate-400 font-medium">Password</label>
                  {mode === 'login' && (
                    <button
                      type="button"
                      onClick={() => { setMode('forgot'); resetMessages(); }}
                      className="text-xs text-indigo-400 hover:text-indigo-300 transition-colors cursor-pointer"
                    >
                      Forgot Password?
                    </button>
                  )}
                </div>
                <div className="relative">
                  <span className="material-symbols-outlined text-base text-slate-500 absolute left-3 top-1/2 -translate-y-1/2" aria-hidden="true">lock</span>
                  <input
                    id="password"
                    name="password"
                    type={showPassword ? 'text' : 'password'}
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    placeholder="••••••••••••"
                    className="w-full pl-9 pr-12 py-2 bg-[#0B1326] border border-white/[0.08] focus:border-indigo-500/50 rounded-xl text-base text-slate-200 focus:outline-none font-mono"
                    required
                  />
                  <button
                    type="button"
                    aria-label={showPassword ? 'Hide password' : 'Show password'}
                    onClick={() => setShowPassword(!showPassword)}
                    className="absolute right-3 top-1/2 -translate-y-1/2 text-slate-500 hover:text-slate-300 cursor-pointer"
                  >
                    <span className="material-symbols-outlined text-base" aria-hidden="true">
                      {showPassword ? 'visibility_off' : 'visibility'}
                    </span>
                  </button>
                </div>

                {mode === 'signup' && password.length > 0 && (
                  <div className="space-y-1.5 pt-1">
                    <div className="flex items-center justify-between text-xs">
                      <span className="text-slate-400">Password Strength:</span>
                      <span
                        className={`font-semibold ${
                          strengthScore <= 1 ? 'text-rose-400' : strengthScore <= 3 ? 'text-amber-400' : 'text-emerald-400'
                        }`}
                      >
                        {strengthScore <= 1 ? 'Weak' : strengthScore <= 3 ? 'Medium' : 'Strong'}
                      </span>
                    </div>
                    <div className="grid grid-cols-4 gap-1 h-1.5 rounded-full overflow-hidden bg-white/[0.06]">
                      <div className={strengthScore >= 1 ? (strengthScore === 1 ? 'bg-rose-500' : strengthScore <= 3 ? 'bg-amber-500' : 'bg-emerald-500') : 'bg-transparent'} />
                      <div className={strengthScore >= 2 ? (strengthScore <= 3 ? 'bg-amber-500' : 'bg-emerald-500') : 'bg-transparent'} />
                      <div className={strengthScore >= 3 ? (strengthScore <= 3 ? 'bg-amber-500' : 'bg-emerald-500') : 'bg-transparent'} />
                      <div className={strengthScore === 4 ? 'bg-emerald-500' : 'bg-transparent'} />
                    </div>
                  </div>
                )}
              </div>
            )}

            {mode === 'login' && (
              <div className="flex items-center space-x-2 pt-0.5">
                <input
                  type="checkbox"
                  id="rememberMe"
                  checked={rememberMe}
                  onChange={(e) => setRememberMe(e.target.checked)}
                  className="text-base w-4 h-4 accent-emerald-400 rounded cursor-pointer"
                />
                <label htmlFor="rememberMe" className="text-xs text-slate-400 cursor-pointer select-none">
                  Keep me signed in
                </label>
              </div>
            )}

            <button
              id="submit-btn"
              type="submit"
              disabled={loading}
              style={{ padding: '0.625em 1.25em' }}
              className="w-full bg-gradient-to-r from-emerald-600 to-indigo-600 hover:from-emerald-500 hover:to-indigo-500 text-white rounded-xl text-xs font-bold transition-all shadow-lg shadow-indigo-600/20 flex items-center justify-center space-x-2 mt-2 disabled:opacity-50 cursor-pointer"
            >
              <span>
                {loading
                  ? 'Processing...'
                  : mode === 'login'
                    ? 'Sign In'
                    : mode === 'signup'
                      ? 'Submit Access Request'
                      : 'Send Password Reset Link'}
              </span>
              <span className="material-symbols-outlined text-base" aria-hidden="true">arrow_forward</span>
            </button>
          </form>
        )}

        {mode === 'login' && (
          <div className="pt-2 border-t border-white/[0.06] space-y-2">
            <div className="text-center text-xs text-slate-500 uppercase tracking-wider">
              Enterprise Single Sign-On
            </div>
            <a
              href="/api/v1/auth/oidc/authorize?app=cpo&next=%2Fcpo%2F"
              style={{ padding: '0.5em 1em' }}
              className="w-full rounded-xl bg-white/[0.04] hover:bg-white/[0.08] border border-white/[0.08] text-slate-300 hover:text-white text-xs font-medium flex items-center justify-center space-x-2 transition-colors"
            >
              <span className="material-symbols-outlined text-sm text-indigo-400" aria-hidden="true">key</span>
              <span>Continue with Single Sign-On</span>
            </a>
          </div>
        )}
      </div>
    </div>
  );
};
