import {
  type NavigationFailure,
  type RouteLocationNormalized,
  type RouteLocationRaw,
  createRouter,
  createWebHashHistory
} from 'vue-router'

import { useAuthStore } from '@/stores/auth'

const router = createRouter({
  history: createWebHashHistory(import.meta.env.BASE_URL),
  routes: [
    {
      path: '/login',
      name: 'login',
      component: () => import('@/views/LoginView.vue'),
      meta: { public: true }
    },
    {
      path: '/',
      name: 'home',
      component: () => import('@/views/HomeView.vue'),
      meta: { requiresAuth: true }
    },
    {
      path: '/boards/:name',
      name: 'board',
      component: () => import('@/views/BoardView.vue'),
      meta: { requiresAuth: true }
    },
    {
      path: '/boards/:name/view',
      name: 'board-kiosk',
      component: () => import('@/views/BoardView.vue'),
      meta: { requiresAuth: true, kiosk: true }
    },
    {
      path: '/admin',
      component: () => import('@/views/AdminLayout.vue'),
      meta: { requiresAuth: true },
      children: [
        {
          path: '',
          redirect: () => {
            const auth = useAuthStore()
            return auth.isAdmin ? '/admin/users' : '/admin/connections'
          }
        },
        {
          path: 'users',
          name: 'admin-users',
          component: () => import('@/views/admin/UsersView.vue'),
          meta: { requiresAdmin: true }
        },
        {
          path: 'roles',
          name: 'admin-roles',
          component: () => import('@/views/admin/RolesView.vue'),
          meta: { requiresAdmin: true }
        },
        {
          path: 'connections',
          name: 'admin-connections',
          component: () => import('@/views/admin/ConnectionsView.vue'),
          meta: { requiresConfigure: true }
        },
        {
          path: 'settings',
          name: 'admin-settings',
          component: () => import('@/views/admin/GlobalSettingsView.vue'),
          meta: { requiresConfigure: true }
        },
        {
          path: 'system',
          name: 'admin-system',
          component: () => import('@/views/admin/SystemSettingsView.vue'),
          meta: { requiresConfigure: true }
        },
        {
          path: 'icons',
          name: 'admin-icons',
          component: () => import('@/views/admin/ImagesView.vue'),
          meta: { requiresConfigure: true }
        }
      ]
    },
    {
      path: '/change-password',
      name: 'change-password',
      component: () => import('@/views/ChangePasswordView.vue'),
      meta: { requiresAuth: true }
    }
  ]
})

/** Where a login may send back to: a page of this app, not the login. */
export function safeRedirect(value: unknown): string | null {
  return typeof value === 'string' &&
    value.startsWith('/') &&
    !value.startsWith('//') &&
    !value.startsWith('/login')
    ? value
    : null
}

export async function authGuard(
  to: RouteLocationNormalized
): Promise<RouteLocationRaw | undefined> {
  const auth = useAuthStore()
  await auth.init()

  // In Checkmk mode the CMK theme can change at any time (ajax_ui_theme).
  // Re-fetch the user profile on every navigation so the theme stays in sync.
  // Use isCheckmkDeployment (URL-based) so this also runs when SSO temporarily
  // failed and the user logged in manually.
  if (auth.ssoActive || auth.isCheckmkDeployment) {
    auth.fetchCurrentUser()
  }

  if (to.meta.requiresAuth && !auth.isAuthenticated) {
    return loginFor(to)
  }
  if (to.meta.requiresAdmin && !auth.isAdmin) {
    return { name: 'home' }
  }
  if (to.meta.requiresConfigure && !auth.canConfigure) {
    return { name: 'home' }
  }
  if (auth.isAuthenticated && auth.user?.must_change_password && to.name !== 'change-password') {
    return { name: 'change-password' }
  }
  if (to.name === 'login' && auth.isAuthenticated) {
    // Signed in on the way (a Checkmk session): go where the login was for.
    const redirect = safeRedirect(to.query.redirect)
    return redirect ? { path: redirect } : { name: 'home' }
  }
  return undefined
}

export function loginFor(to: RouteLocationNormalized): RouteLocationRaw {
  return { name: 'login', query: { redirect: to.fullPath } }
}

// While a navigation is under way the current route is still the one being
// left, so a session that ends meanwhile is sent to the login once it lands.
let pendingTo: RouteLocationNormalized | null = null

export function navigationPending(): boolean {
  return pendingTo !== null
}

export function navigationStarts(to: RouteLocationNormalized) {
  pendingTo = to
}

export function navigationLanded(to: RouteLocationNormalized, failure?: NavigationFailure | void) {
  if (to === pendingTo) pendingTo = null
  if (!failure && to.meta.requiresAuth && !useAuthStore().isAuthenticated) {
    void router.replace(loginFor(to))
  }
}

router.beforeEach(navigationStarts)
router.beforeEach(authGuard)
router.afterEach((to, _from, failure) => navigationLanded(to, failure))
router.onError(() => {
  pendingTo = null
})

export default router
