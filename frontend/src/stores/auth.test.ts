import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { TokenResponse, UserRead } from '@/types/api'

const { mockPush, mockReplace, mockRoute, mockPending, mockAuthApi, ApiError } = vi.hoisted(() => {
  class ApiError extends Error {
    constructor(
      public status: number,
      message: string,
      public detail?: unknown
    ) {
      super(message)
      this.name = 'ApiError'
    }
  }
  return {
    mockPush: vi.fn(),
    mockReplace: vi.fn(),
    mockPending: { value: false },
    mockRoute: {
      value: { query: {}, meta: {} as Record<string, unknown>, fullPath: '/' }
    },
    mockAuthApi: {
      login: vi.fn(),
      logout: vi.fn(),
      refresh: vi.fn(),
      me: vi.fn(),
      sso: vi.fn().mockRejectedValue(new Error('no sso'))
    },
    ApiError
  }
})

vi.mock('@/api/client', () => ({
  ACCESS_TOKEN_KEY: 'orbvis_access_token',
  ApiError,
  authApi: mockAuthApi,
  settingsApi: { get: vi.fn().mockResolvedValue({}), update: vi.fn() },
  boardsApi: { list: vi.fn(), get: vi.fn(), create: vi.fn(), delete: vi.fn() },
  connectionsApi: { list: vi.fn(), create: vi.fn(), update: vi.fn(), delete: vi.fn() }
}))

vi.mock('@/router', () => ({
  default: {
    push: mockPush,
    replace: mockReplace,
    currentRoute: mockRoute
  },
  navigationPending: () => mockPending.value,
  loginFor: (to: { fullPath: string }) => ({ name: 'login', query: { redirect: to.fullPath } }),
  safeRedirect: (v: unknown) => (typeof v === 'string' && v.startsWith('/') ? v : null)
}))

vi.mock('@/i18n', () => ({
  setLanguage: vi.fn().mockResolvedValue(undefined)
}))

const sampleUser: UserRead = {
  user_id: 1,
  name: 'testuser',
  is_active: true,
  is_admin: false,
  must_change_password: false,
  theme: 'system',
  language: 'en',
  cmk_theme: null,
  cmk_language: null,
  cmk_inline_help: false,
  can_configure: false,
  can_create_boards: false,
  command_permissions: [],
  roles: [],
  permissions: []
}

const adminUser: UserRead = { ...sampleUser, is_admin: true }

const sampleTokens: TokenResponse = {
  access_token: 'access-abc',
  refresh_token: 'refresh-xyz',
  token_type: 'bearer'
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  sessionStorage.clear()
  mockAuthApi.sso.mockRejectedValue(new Error('no sso'))
  mockRoute.value = { query: {}, meta: {}, fullPath: '/' }
  mockPending.value = false
})

describe('useAuthStore', () => {
  it('starts unauthenticated', async () => {
    const { useAuthStore } = await import('./auth')
    const store = useAuthStore()
    expect(store.isAuthenticated).toBe(false)
    expect(store.accessToken).toBeNull()
    expect(store.user).toBeNull()
  })

  it('isAuthenticated is false when only token set', async () => {
    const { useAuthStore } = await import('./auth')
    const store = useAuthStore()
    store.accessToken = 'token'
    expect(store.isAuthenticated).toBe(false)
  })

  it('isAuthenticated is true when token and user set', async () => {
    const { useAuthStore } = await import('./auth')
    const store = useAuthStore()
    store.accessToken = 'token'
    store.user = sampleUser
    expect(store.isAuthenticated).toBe(true)
  })

  it('isAdmin reflects user.is_admin', async () => {
    const { useAuthStore } = await import('./auth')
    const store = useAuthStore()
    store.user = sampleUser
    expect(store.isAdmin).toBe(false)
    store.user = adminUser
    expect(store.isAdmin).toBe(true)
  })

  it('canConfigure / canCreateBoards reflect the capability flags', async () => {
    const { useAuthStore } = await import('./auth')
    const store = useAuthStore()
    store.user = sampleUser
    expect(store.canConfigure).toBe(false)
    expect(store.canCreateBoards).toBe(false)
    store.user = { ...sampleUser, can_configure: true, can_create_boards: true }
    expect(store.canConfigure).toBe(true)
    expect(store.canCreateBoards).toBe(true)
  })

  it('canConfigure / canCreateBoards fall back to is_admin for older backends', async () => {
    const { useAuthStore } = await import('./auth')
    const store = useAuthStore()
    // Simulate a /me payload from a backend that predates the capability flags.
    const legacyAdmin = { ...adminUser } as Partial<UserRead>
    delete legacyAdmin.can_configure
    delete legacyAdmin.can_create_boards
    store.user = legacyAdmin as UserRead
    expect(store.canConfigure).toBe(true)
    expect(store.canCreateBoards).toBe(true)
  })

  it('login() sets tokens and navigates home on success', async () => {
    const { useAuthStore } = await import('./auth')
    mockAuthApi.login.mockResolvedValue(sampleTokens)
    mockAuthApi.me.mockResolvedValue(sampleUser)

    const store = useAuthStore()
    await store.login('testuser', 'password')

    expect(store.accessToken).toBe('access-abc')
    expect(store.user).toEqual(sampleUser)
    expect(mockPush).toHaveBeenCalledWith({ name: 'home' })
  })

  it('login() surfaces failure via the error state without rejecting', async () => {
    const { useAuthStore } = await import('./auth')
    mockAuthApi.login.mockRejectedValue(new Error('Invalid credentials'))

    const store = useAuthStore()
    // Must not reject: the submit handler doesn't catch, so a re-throw would
    // be an unhandled rejection on every failed login.
    await store.login('bad', 'bad')
    expect(store.error).toBe('Invalid credentials')
    expect(store.loading).toBe(false)
    expect(store.user).toBeNull()
  })

  it('logout() clears auth state and navigates to login', async () => {
    const { useAuthStore } = await import('./auth')
    mockAuthApi.logout.mockResolvedValue(undefined)

    const store = useAuthStore()
    store.accessToken = 'token'
    store.user = sampleUser
    sessionStorage.setItem('orbvis_access_token', 'token')

    await store.logout()

    expect(store.accessToken).toBeNull()
    expect(store.user).toBeNull()
    expect(sessionStorage.getItem('orbvis_access_token')).toBeNull()
    expect(mockPush).toHaveBeenCalledWith('/login')
  })

  it('refreshAccessToken() updates token on success', async () => {
    const { useAuthStore } = await import('./auth')
    mockAuthApi.refresh.mockResolvedValue({
      access_token: 'new-access',
      refresh_token: 'refresh-xyz'
    })

    const store = useAuthStore()
    store.refreshToken = 'refresh-xyz'

    const ok = await store.refreshAccessToken()
    expect(ok).toBe(true)
    expect(store.accessToken).toBe('new-access')
  })

  it('refreshAccessToken() keeps the rotated refresh token for the next refresh', async () => {
    const { useAuthStore } = await import('./auth')
    mockAuthApi.refresh
      .mockResolvedValueOnce({ access_token: 'access-2', refresh_token: 'refresh-2' })
      .mockResolvedValueOnce({ access_token: 'access-3', refresh_token: 'refresh-3' })

    const store = useAuthStore()
    store.refreshToken = 'refresh-1'

    expect(await store.refreshAccessToken()).toBe(true)
    expect(await store.refreshAccessToken()).toBe(true)
    expect(mockAuthApi.refresh).toHaveBeenNthCalledWith(1, 'refresh-1')
    expect(mockAuthApi.refresh).toHaveBeenNthCalledWith(2, 'refresh-2')
    expect(store.accessToken).toBe('access-3')
    expect(sessionStorage.getItem('orbvis_refresh_token')).toBe('refresh-3')
  })

  it('refreshAccessToken() shares one refresh between concurrent callers', async () => {
    const { useAuthStore } = await import('./auth')
    mockAuthApi.refresh.mockResolvedValue({ access_token: 'access-2', refresh_token: 'refresh-2' })

    const store = useAuthStore()
    store.refreshToken = 'refresh-1'

    const results = await Promise.all([store.refreshAccessToken(), store.refreshAccessToken()])
    expect(results).toEqual([true, true])
    expect(mockAuthApi.refresh).toHaveBeenCalledOnce()
  })

  it('refreshAccessToken() returns false when no refresh token', async () => {
    const { useAuthStore } = await import('./auth')
    const store = useAuthStore()
    const ok = await store.refreshAccessToken()
    expect(ok).toBe(false)
  })

  it('refreshAccessToken() clears auth and returns false when refused', async () => {
    const { useAuthStore } = await import('./auth')
    mockAuthApi.refresh.mockRejectedValue(new ApiError(401, 'Token expired'))

    const store = useAuthStore()
    store.refreshToken = 'expired-refresh'
    store.accessToken = 'old-access'
    store.user = sampleUser

    const ok = await store.refreshAccessToken()
    expect(ok).toBe(false)
    expect(store.accessToken).toBeNull()
    expect(store.user).toBeNull()
  })

  describe('init() with pending Checkmk 2FA', () => {
    const originalLocation = window.location

    function stubLocation(assignMock: ReturnType<typeof vi.fn>) {
      Object.defineProperty(window, 'location', {
        configurable: true,
        value: {
          pathname: '/heute/orbvis/',
          search: '',
          hash: '#/home',
          assign: assignMock
        }
      })
    }

    // init() logs the failed SSO probe (401 / "No valid Checkmk session") on
    // purpose; swallow those expected warnings for this block's error paths.
    let warnSpy: ReturnType<typeof vi.spyOn>
    let errorSpy: ReturnType<typeof vi.spyOn>
    beforeEach(() => {
      warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
      errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    })

    afterEach(() => {
      warnSpy.mockRestore()
      errorSpy.mockRestore()
      Object.defineProperty(window, 'location', {
        configurable: true,
        value: originalLocation
      })
    })

    it('redirects to the Checkmk 2FA page when SSO reports it pending', async () => {
      const assignMock = vi.fn()
      stubLocation(assignMock)
      mockAuthApi.sso.mockRejectedValue(
        new ApiError(401, 'HTTP 401', { detail: 'two_factor_required' })
      )

      const { useAuthStore } = await import('./auth')
      await useAuthStore().init()

      expect(assignMock).toHaveBeenCalledWith(
        '/heute/check_mk/user_login_two_factor.py?_origtarget=' +
          encodeURIComponent('/heute/orbvis/#/home')
      )
      expect(sessionStorage.getItem('orbvis_2fa_redirect')).toBe('1')
    })

    it('does not redirect twice — falls back to the form when still pending', async () => {
      const assignMock = vi.fn()
      stubLocation(assignMock)
      sessionStorage.setItem('orbvis_2fa_redirect', '1')
      mockAuthApi.sso.mockRejectedValue(
        new ApiError(401, 'HTTP 401', { detail: 'two_factor_required' })
      )

      const { useAuthStore } = await import('./auth')
      await useAuthStore().init()

      expect(assignMock).not.toHaveBeenCalled()
      expect(sessionStorage.getItem('orbvis_2fa_redirect')).toBeNull()
    })

    it('does not redirect on a plain SSO 401 (no Checkmk session)', async () => {
      const assignMock = vi.fn()
      stubLocation(assignMock)
      mockAuthApi.sso.mockRejectedValue(
        new ApiError(401, 'No valid Checkmk session', {
          detail: 'No valid Checkmk session'
        })
      )

      const { useAuthStore } = await import('./auth')
      await useAuthStore().init()

      expect(assignMock).not.toHaveBeenCalled()
    })
  })
})

describe('useAuthStore when a refresh is refused', () => {
  const originalLocation = window.location

  beforeEach(() => {
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { pathname: '/heute/orbvis/', search: '', hash: '#/boards/b1' }
    })
    mockAuthApi.refresh.mockRejectedValue(new ApiError(401, 'HTTP 401'))
    mockRoute.value = { query: {}, meta: { requiresAuth: true }, fullPath: '/boards/b1' }
  })

  afterEach(() => {
    Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
  })

  async function signedIn(sso: boolean) {
    const { useAuthStore } = await import('./auth')
    const store = useAuthStore()
    store.accessToken = 'old-access'
    store.refreshToken = 'old-refresh'
    store.user = sampleUser
    store.ssoActive = sso
    return store
  }

  it('signs an SSO session in anew with the Checkmk session', async () => {
    mockAuthApi.sso.mockResolvedValue({ ...sampleTokens, access_token: 'fresh-access' })
    mockAuthApi.me.mockResolvedValue(sampleUser)
    const store = await signedIn(true)
    expect(await store.refreshAccessToken()).toBe(true)
    expect(store.accessToken).toBe('fresh-access')
    expect(mockReplace).not.toHaveBeenCalled()
  })

  it('never turns a password session into the Checkmk session', async () => {
    mockAuthApi.sso.mockResolvedValue(sampleTokens)
    const store = await signedIn(false)
    expect(await store.refreshAccessToken()).toBe(false)
    expect(mockAuthApi.sso).not.toHaveBeenCalled()
    expect(store.accessToken).toBeNull()
  })

  it('sends an open board to the login and back to it', async () => {
    const store = await signedIn(true)
    expect(await store.refreshAccessToken()).toBe(false)
    expect(mockReplace).toHaveBeenCalledWith({
      name: 'login',
      query: { redirect: '/boards/b1' }
    })
  })

  it('does not hand the page to another Checkmk user', async () => {
    mockAuthApi.sso.mockResolvedValue({ ...sampleTokens, access_token: 'other-access' })
    mockAuthApi.me.mockResolvedValue({ ...sampleUser, name: 'someone-else' })
    const store = await signedIn(true)
    expect(await store.refreshAccessToken()).toBe(false)
    expect(store.accessToken).toBeNull()
    expect(mockReplace).toHaveBeenCalled()
  })

  it('keeps the session when the server is only out of reach', async () => {
    mockAuthApi.refresh.mockRejectedValue(new TypeError('Failed to fetch'))
    const store = await signedIn(true)
    expect(await store.refreshAccessToken()).toBe(false)
    expect(store.accessToken).toBe('old-access')
    expect(mockAuthApi.sso).not.toHaveBeenCalled()
    expect(mockReplace).not.toHaveBeenCalled()
  })

  it('leaves the login to a navigation under way', async () => {
    mockPending.value = true
    const store = await signedIn(false)
    expect(await store.refreshAccessToken()).toBe(false)
    expect(store.accessToken).toBeNull()
    expect(mockReplace).not.toHaveBeenCalled()
  })
})
