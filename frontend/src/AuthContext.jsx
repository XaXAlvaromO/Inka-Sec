import { createContext, useContext, useEffect, useMemo, useState } from 'react';
import { api } from './api';

const AuthContext = createContext(null);

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let active = true;
    api.auth.me()
      .then((data) => { if (active) setUser(data?.user || null); })
      .catch(() => { if (active) setUser(null); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, []);

  const value = useMemo(() => ({
    user,
    loading,
    async login(credentials) {
      const result = await api.auth.login(credentials);
      if (!result?.user && !result?.requires_2fa) {
        throw new Error('La API no devolvió una sesión válida. Verifica la conexión del frontend con el backend.');
      }
      if (result?.user) setUser(result.user);
      return result;
    },
    async verify2FA(payload) {
      const result = await api.auth.verify2FA(payload);
      if (result?.user) setUser(result.user);
      return result;
    },
    async changePassword(payload) {
      const result = await api.auth.changePassword(payload);
      if (result?.user) setUser(result.user);
      return result;
    },
    async logout() {
      try { await api.auth.logout(); } finally { setUser(null); }
    },
  }), [user, loading]);

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const context = useContext(AuthContext);
  if (!context) throw new Error('useAuth debe usarse dentro de AuthProvider');
  return context;
}
