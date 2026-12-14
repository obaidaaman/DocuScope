import axios from 'axios'

const TOKEN_STORAGE_KEY = 'superdocs_access_token'

export function setStoredAccessToken(token) {
  try {
    if (token) {
      localStorage.setItem(TOKEN_STORAGE_KEY, token)
    } else {
      localStorage.removeItem(TOKEN_STORAGE_KEY)
    }
  } catch {
    // storage unavailable
  }
}

export function getStoredAccessToken() {
  try {
    return localStorage.getItem(TOKEN_STORAGE_KEY) || ''
  } catch {
    return ''
  }
}

const api = axios.create({
  baseURL: import.meta.env.VITE_API_URL || '/api',
  withCredentials: true,
})

api.interceptors.request.use((config) => {
  const token = getStoredAccessToken()
  if (token && !config.headers?.Authorization) {
    config.headers = config.headers || {}
    config.headers.Authorization = `Bearer ${token}`
  }
  return config
})

export function apiUrl(path) {
  const base = (import.meta.env.VITE_API_URL || '/api').replace(/\/$/, '')
  const rel = String(path || '').startsWith('/') ? path : `/${path}`
  return `${base}${rel}`
}

export function wsUrl(path) {
  const rel = String(path || '').startsWith('/') ? path : `/${path}`
  const rawBase = (import.meta.env.VITE_API_URL || '').trim().replace(/\/$/, '')
  if (/^https?:\/\//i.test(rawBase)) {
    const wsBase = rawBase.replace(/^http/i, 'ws')
    return `${wsBase}${rel}`
  }
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${protocol}//${window.location.host}${rel}`
}

export function errorMessage(err) {
  const d = err?.response?.data?.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d) && d.length) return d.map((x) => x.msg).join('. ')
  if (!err?.response) return 'Cannot reach the server. Is the backend running?'
  return 'Something went wrong. Please try again.'
}

export default api
