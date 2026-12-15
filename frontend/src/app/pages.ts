export const pages = [
  { id: 'guide', selector: '[data-guide-root]', load: () => import('@/pages/guide') },
  { id: 'tasks', selector: '[data-task-list-panel]', load: () => import('@/pages/tasks') },
  { id: 'models', selector: '.provider-modal-form', load: () => import('@/pages/models') },
  {
    id: 'reports',
    selector: '[data-task-detail], [data-report-audit]',
    load: () => import('@/pages/reports'),
  },
  { id: 'settings', selector: '.settings-section', load: () => import('@/pages/settings') },
  {
    id: 'permissions',
    selector: '[data-user-domains-page]',
    load: () => import('@/pages/permissions'),
  },
] as const
