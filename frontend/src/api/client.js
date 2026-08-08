import axios from 'axios'

// Axios instance pointing at the backend through the Vite /api proxy.
const api = axios.create({
  baseURL: '/api',
  timeout: 15000,
})

export default api
