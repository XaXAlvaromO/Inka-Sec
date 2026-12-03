const API_BASE_URL = (
  import.meta.env.VITE_API_URL || 'http://localhost:8001/api/v1'
).replace(/\/+$/, '');

function getCookie(name) {
  const match = document.cookie.match(
    new RegExp(`(?:^|; )${name.replace(/[.$?*|{}()[\]\\/+^]/g, '\\$&')}=([^;]*)`),
  );
  return match ? decodeURIComponent(match[1]) : null;
}

export class ApiError extends Error {
  constructor(message, status = 0, data = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.data = data;
  }
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// El backend gratuito de Render "duerme" tras un rato sin tráfico: la primera petición
// después de eso puede tardar en despertarlo o fallar una vez mientras arranca. Eso es lo
// que normalmente se siente como "la página falla al cargar, pero funciona si recargo".
// Reintentamos automáticamente solo las LECTURAS (GET) para que la persona no vea ese error
// — nunca una creación, edición o borrado, para no repetir por accidente una acción que sí
// cambia datos.
const RETRYABLE_STATUS = new Set([502, 503, 504]);
const MAX_ATTEMPTS = 3;

async function fetchWithWakeupRetry(url, init, canRetry) {
  for (let attempt = 1; ; attempt += 1) {
    try {
      const response = await fetch(url, init);
      if (canRetry && RETRYABLE_STATUS.has(response.status) && attempt < MAX_ATTEMPTS) {
        await sleep(attempt * 1500);
        continue;
      }
      return response;
    } catch (err) {
      if (canRetry && attempt < MAX_ATTEMPTS) {
        await sleep(attempt * 1500);
        continue;
      }
      throw err;
    }
  }
}

async function request(path, options = {}) {
  const { body, headers = {}, ...rest } = options;
  const csrf = getCookie('inka_csrf');
  const method = (rest.method || 'GET').toUpperCase();

  const response = await fetchWithWakeupRetry(`${API_BASE_URL}${path}`, {
    credentials: 'include',
    cache: 'no-store',
    ...rest,
    headers: {
      Accept: 'application/json',
      ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      ...(csrf ? { 'X-CSRF-Token': csrf } : {}),
      ...headers,
    },
    ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
  }, method === 'GET');

  if (response.status === 204) return null;

  const contentType = response.headers.get('content-type') || '';
  const data = contentType.includes('application/json') ? await response.json() : null;

  if (!response.ok) {
    const detail = Array.isArray(data?.detail)
      ? data.detail.map((issue) => issue.msg).join(' ') : data?.detail;
    const safeMessage =
      response.status === 401 && !['/auth/login', '/auth/2fa/verify'].includes(path)
        ? 'La sesión no es válida o ha expirado.'
        : detail || data?.message || 'No se pudo completar la solicitud.';
    throw new ApiError(safeMessage, response.status, data);
  }

  return data;
}

export const api = {
  auth: {
    login: (payload) => request('/auth/login', { method: 'POST', body: payload }),
    verify2FA: (payload) => request('/auth/2fa/verify', { method: 'POST', body: payload }),
    me: () => request('/auth/me'),
    logout: () => request('/auth/logout', { method: 'POST' }),
    changePassword: (payload) => request('/auth/change-password', { method: 'POST', body: payload }),
  },

  worker: {
    dashboard: () => request('/worker/dashboard'),
    module: (id) => request(`/worker/modules/${id}`),
    saveComb: (id, payload) => request(`/worker/modules/${id}/comb`, { method: 'POST', body: payload }),
    gradeCapacity: (id, payload) => request(`/worker/modules/${id}/capacity`, { method: 'POST', body: payload }),
    saveReflections: (id, payload) => request(`/worker/modules/${id}/reflections`, { method: 'POST', body: payload }),
    completeModule: (id) => request(`/worker/modules/${id}/complete`, { method: 'POST' }),
    answerChallenge: (id, payload) => request(`/worker/challenges/${id}/answer`, { method: 'POST', body: payload }),
    checkStep: (id, payload) => request(`/worker/challenges/${id}/check`, { method: 'POST', body: payload }),
    certificates: () => request('/worker/certificates'),
    renewalQuiz: (id) => request(`/worker/certificates/${encodeURIComponent(id)}/renewal`),
    renew: (id, payload) => request(`/worker/certificates/${encodeURIComponent(id)}/renewal`, { method: 'POST', body: payload }),
    certificatePdf: async (id) => {
      const response = await fetch(`${API_BASE_URL}/worker/certificates/${encodeURIComponent(id)}/pdf`, {
        credentials: 'include',
        cache: 'no-store',
      });
      if (!response.ok) throw new ApiError('No se pudo descargar el certificado.', response.status);
      return response.blob();
    },
  },

  certificates: {
    verify: (code) => request(`/certificates/verify/${encodeURIComponent(code)}`),
  },

  manager: {
    dashboard: () => request('/manager/dashboard'),
    topics: () => request('/manager/topics'),
    getModule: (id) => request(`/manager/modules/${encodeURIComponent(id)}`),
    createModule: (payload) => request('/manager/modules', { method: 'POST', body: payload }),
    updateModule: (id, payload) => request(`/manager/modules/${encodeURIComponent(id)}`, { method: 'PUT', body: payload }),
    getChallenge: (id) => request(`/manager/challenges/${encodeURIComponent(id)}`),
    createChallenge: (payload) => request('/manager/challenges', { method: 'POST', body: payload }),
    updateChallenge: (id, payload) => request(`/manager/challenges/${encodeURIComponent(id)}`, { method: 'PUT', body: payload }),
    assignable: () => request('/manager/assignable'),
    assignments: () => request('/manager/assignments'),
    createAssignment: (payload) => request('/manager/assignments', { method: 'POST', body: payload }),
    deleteAssignment: (id) => request(`/manager/assignments/${encodeURIComponent(id)}`, { method: 'DELETE' }),
    stats: () => request('/manager/stats'),
  },

  admin: {
    dashboard: () => request('/admin/dashboard'),
    users: () => request('/admin/users'),
    areas: () => request('/admin/areas'),
    createArea: (payload) => request('/admin/areas', { method: 'POST', body: payload }),
    audit: ({ limit = 20, offset = 0, q = '' } = {}) => request(`/admin/audit?${new URLSearchParams({ limit, offset, q })}`),
    reportSummary: () => request('/admin/reports/summary'),
    createUser: (payload) => request('/admin/users', { method: 'POST', body: payload }),
    updateUser: (id, payload) => request(`/admin/users/${encodeURIComponent(id)}`, { method: 'PATCH', body: payload }),
    deleteUser: (id) => request(`/admin/users/${encodeURIComponent(id)}`, { method: 'DELETE' }),
    resetUserPassword: (id) => request(`/admin/users/${encodeURIComponent(id)}/reset-password`, { method: 'POST' }),
    exportReport: async () => {
      const response = await fetch(`${API_BASE_URL}/admin/reports/export`, {
        credentials: 'include',
        cache: 'no-store',
      });

      if (!response.ok) {
        const contentType = response.headers.get('content-type') || '';
        const data = contentType.includes('application/json') ? await response.json().catch(() => null) : null;
        throw new ApiError(data?.detail || 'No se pudo exportar el reporte.', response.status, data);
      }
      return response.blob();
    },
  },

  superadmin: {
    companies: () => request('/superadmin/companies'),
    createCompany: (payload) => request('/superadmin/companies', { method: 'POST', body: payload }),
    companyUsers: (id) => request(`/superadmin/companies/${encodeURIComponent(id)}/users`),
    updateUser: (id, payload) => request(`/superadmin/users/${encodeURIComponent(id)}`, { method: 'PATCH', body: payload }),
    deleteUser: (id) => request(`/superadmin/users/${encodeURIComponent(id)}`, { method: 'DELETE' }),
    resetUserPassword: (id) => request(`/superadmin/users/${encodeURIComponent(id)}/reset-password`, { method: 'POST' }),
  },
};
