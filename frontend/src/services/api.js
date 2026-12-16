import axios from 'axios';

// Local development keeps the convenient backend default. Production must
// receive an explicit VITE_API_URL instead of silently calling localhost.
export const API_BASE_URL = import.meta.env.VITE_API_URL ||
  (import.meta.env.DEV ? 'http://localhost:8080' : '');

// Default timeout so a stalled backend cannot hang the UI forever.
// Uploads and chat override this with longer, explicit timeouts.
const DEFAULT_TIMEOUT_MS = 30000;

const api = axios.create({
  baseURL: API_BASE_URL,
  timeout: DEFAULT_TIMEOUT_MS,
  headers: {
    'Content-Type': 'application/json',
  },
});

/** Pull a readable string out of FastAPI's string or 422-array error shapes. */
export const getApiErrorMessage = (error, fallback = 'Something went wrong') => {
  const detail = error?.response?.data?.detail;
  if (typeof detail === 'string' && detail) return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    const first = detail[0];
    if (typeof first === 'string') return first;
    if (first?.msg) return first.msg;
  }
  return error?.message || fallback;
};

let refreshPromise = null;

/**
 * Exchange the stored refresh token for a new access token. Concurrent callers
 * share one in-flight request so a burst of 401s only refreshes once.
 */
export const refreshSession = async () => {
  if (!refreshPromise) {
    const refreshToken = localStorage.getItem('refresh_token');
    if (!refreshToken) {
      return Promise.reject(new Error('No refresh token stored'));
    }
    refreshPromise = axios
      .post(
        `${API_BASE_URL}/auth/refresh`,
        { refresh_token: refreshToken },
        { timeout: DEFAULT_TIMEOUT_MS }
      )
      .then(({ data }) => {
        localStorage.setItem('access_token', data.access_token);
        if (data.refresh_token) {
          localStorage.setItem('refresh_token', data.refresh_token);
        }
        return data;
      })
      .finally(() => {
        refreshPromise = null;
      });
  }
  return refreshPromise;
};

const clearStoredSession = () => {
  localStorage.removeItem('access_token');
  localStorage.removeItem('refresh_token');
  localStorage.removeItem('dashboardData');
};

// Request interceptor to add JWT token
api.interceptors.request.use(
  (config) => {
    const token = localStorage.getItem('access_token');
    if (token) {
      config.headers.Authorization = `Bearer ${token}`;
    }
    return config;
  },
  (error) => {
    return Promise.reject(error);
  }
);

// Response interceptor: on 401 try one silent refresh + retry, then log out.
api.interceptors.response.use(
  (response) => response,
  async (error) => {
    const original = error.config;
    const status = error.response?.status;
    const isAuthCall = typeof original?.url === 'string' && original.url.startsWith('/auth/');

    if (status === 401 && original && !original._retried && !isAuthCall) {
      original._retried = true;
      try {
        const refreshed = await refreshSession();
        original.headers = original.headers || {};
        original.headers.Authorization = `Bearer ${refreshed.access_token}`;
        return api(original);
      } catch (refreshError) {
        clearStoredSession();
        if (!window.location.pathname.startsWith('/login')) {
          window.location.href = '/login';
        }
        return Promise.reject(error);
      }
    }

    if (status === 401 && !isAuthCall) {
      clearStoredSession();
      if (!window.location.pathname.startsWith('/login')) {
        window.location.href = '/login';
      }
    } else {
      console.error('API Error:', error);
    }

    return Promise.reject(error);
  }
);

const UPLOAD_TIMEOUT_MS = 600000; // OCR + multi-page statements can take minutes
const CHAT_TIMEOUT_MS = 120000;

export const statementAPI = {
  // Process single statement
  processSingleStatement: async (file, password, uploadId = null) => {
    const formData = new FormData();
    formData.append('statement_pdf', file);
    formData.append('password', password);
    if (uploadId) {
      formData.append('upload_id', uploadId);
    }

    const response = await api.post('/process-statement/', formData, {
      timeout: UPLOAD_TIMEOUT_MS,
      headers: {
        'Content-Type': 'multipart/form-data',
      },
    });
    return response.data;
  },

  // Process multiple statements
  processMultipleStatements: async (files, passwords, uploadId = null) => {
    const formData = new FormData();
    files.forEach(file => {
      formData.append('statement_pdfs', file);
    });
    formData.append('passwords', passwords.join(','));
    if (uploadId) {
      formData.append('upload_id', uploadId);
    }

    const response = await api.post('/process-multiple-statements/', formData, {
      timeout: UPLOAD_TIMEOUT_MS,
      headers: {
        'Content-Type': 'multipart/form-data',
      },
    });
    return response.data;
  },
};

export const chatAPI = {
  // The backend owns durable financial-chat context in MongoDB.
  sendQuery: async (query, conversationId = null) => {
    const response = await api.post('/chat', {
      query,
      conversation_id: conversationId || undefined,
    }, { timeout: CHAT_TIMEOUT_MS });
    // response.data = { status, data: { answer, metrics, ... } }
    return response.data;
  },

  // Send investment chat query
  sendInvestmentQuery: async (query) => {
    const response = await api.post('/investment/chat', {
      query
    }, { timeout: CHAT_TIMEOUT_MS });
    return response.data;
  },
};

export const correctionAPI = {
  // Submit correction
  submitCorrection: async (keyword, category) => {
    const response = await api.post('/correct-transaction/', {
      transaction_description_keyword: keyword,
      correct_category: category,
    });
    return response.data;
  },
};

// NEW: Statements API
export const statementsAPI = {
  // Get all statements
  getAllStatements: async () => {
    const response = await api.get('/statements/');
    return response.data;
  },

  // Get specific statement details
  getStatementDetails: async (uploadId) => {
    const response = await api.get(`/statement/${uploadId}`);
    return response.data;
  },

  // Delete statement
  deleteStatement: async (uploadId) => {
    const response = await api.delete(`/statement/${uploadId}`);
    return response.data;
  },

  // Check background task status
  getBackgroundStatus: async (uploadId) => {
    const response = await api.get(`/background-status/${uploadId}`);
    return response.data;
  },
};

// NEW: Transactions API
export const transactionsAPI = {
  // Update transaction category
  updateCategory: async (transactionId, newCategory) => {
    const response = await api.put(`/api/transactions/${transactionId}/category`, {
      new_category: newCategory
    });
    return response.data;
  },
};

export default api;
