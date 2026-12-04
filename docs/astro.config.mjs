import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';

export default defineConfig({
  site: 'https://giovi321.github.io',
  base: '/asclepius',
  integrations: [
    starlight({
      title: 'Asclepius',
      description: 'Self-hosted medical records manager — documentation',
      components: {
        Head: './src/components/Head.astro',
      },
      customCss: ['./src/styles/diagrams.css'],
      head: [
        {
          tag: 'link',
          attrs: { rel: 'preconnect', href: 'https://fonts.googleapis.com' },
        },
        {
          tag: 'link',
          attrs: { rel: 'preconnect', href: 'https://fonts.gstatic.com', crossorigin: '' },
        },
        {
          tag: 'link',
          attrs: {
            rel: 'stylesheet',
            href: 'https://fonts.googleapis.com/css2?family=Instrument+Serif:ital@0;1&family=Geist:wght@400;500;600&family=Geist+Mono:wght@400;500;600&display=swap',
          },
        },
      ],
      logo: {
        src: './src/assets/logo.svg',
        replacesTitle: false,
      },
      social: [
        {
          icon: 'github',
          label: 'GitHub',
          href: 'https://github.com/giovi321/asclepius',
        },
      ],
      editLink: {
        baseUrl: 'https://github.com/giovi321/asclepius/edit/main/docs/',
      },
      sidebar: [
        { label: 'Home', link: '/' },
        {
          label: 'Getting Started',
          items: [
            { label: 'Installation', link: '/getting-started/installation/' },
            { label: 'Configuration', link: '/getting-started/configuration/' },
            { label: 'First Steps', link: '/getting-started/first-steps/' },
          ],
        },
        {
          label: 'Architecture',
          items: [
            { label: 'Overview', link: '/architecture/overview/' },
            { label: 'Database Schema', link: '/architecture/database/' },
            { label: 'Processing Pipeline', link: '/architecture/pipeline/' },
            { label: 'Vault Structure', link: '/architecture/vault-structure/' },
          ],
        },
        {
          label: 'User Guide',
          items: [
            { label: 'Documents', link: '/user-guide/documents/' },
            { label: 'Medical Events', link: '/user-guide/medical-events/' },
            { label: 'Timeline', link: '/user-guide/timeline/' },
            { label: 'Lab Results', link: '/user-guide/lab-results/' },
            { label: 'Imaging', link: '/user-guide/imaging/' },
            { label: 'Chat', link: '/user-guide/chat/' },
            { label: 'Search', link: '/user-guide/search/' },
            { label: 'Normalization', link: '/user-guide/normalization/' },
          ],
        },
        {
          label: 'Admin Guide',
          items: [
            { label: 'User Management', link: '/admin-guide/user-management/' },
            { label: 'Session Management', link: '/admin-guide/session-management/' },
            { label: 'LLM Configuration', link: '/admin-guide/llm-configuration/' },
            { label: 'Doctor shares', link: '/admin-guide/doctor-shares/' },
            { label: 'Backup & Restore', link: '/admin-guide/backup-restore/' },
            { label: 'Security model', link: '/admin-guide/security-model/' },
          ],
        },
        {
          label: 'API Reference',
          items: [
            { label: 'Authentication', link: '/api-reference/authentication/' },
            { label: 'Endpoints', link: '/api-reference/endpoints/' },
          ],
        },
        {
          label: 'Development',
          items: [
            { label: 'Setup', link: '/development/setup/' },
            { label: 'Contributing', link: '/development/contributing/' },
          ],
        },
      ],
    }),
  ],
});
