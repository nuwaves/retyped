import type { NextConfig } from "next";
import bundleAnalyzer from '@next/bundle-analyzer';
import { DJANGO_BACKEND } from '@/app/_config/env';

const withBundleAnalyzer = bundleAnalyzer({
  enabled: process.env.ANALYZE === 'true',
});

const nextConfig: NextConfig = {
  output: "standalone",

  // Compiler optimizations
  compiler: {
    // Remove console.log in production
    removeConsole: process.env.NODE_ENV === 'production',
  },

  // Optimize package imports for better tree-shaking
  experimental: {
    optimizePackageImports: [
      'framer-motion',
      '@fortawesome/react-fontawesome',
      '@fortawesome/free-solid-svg-icons',
      '@fortawesome/free-regular-svg-icons',
      '@fortawesome/free-brands-svg-icons',
    ],
    // Inline CSS to eliminate render-blocking resources
    inlineCss: true,
  },

  images: {
    // Remote images go through /api/artwork (see imageLoader), so the optimizer
    // itself only reads these local paths and static imports.
    loaderFile: "./app/_lib/imageLoader.ts",
    localPatterns: [
      { pathname: "/api/artwork" },
      { pathname: "/placeholder-podcast.png", search: "" },
    ],
    deviceSizes: [320, 384, 640, 750, 828, 1080, 1200, 1920, 2048, 3840],
    imageSizes: [64, 75, 288, 302],
  },
  async rewrites() {
    return {
      beforeFiles: [
        {
          source: '/sitemap.xml',
          destination: `${DJANGO_BACKEND}/sitemap.xml`,
        },
        {
          source: '/sitemap-episodes:id.xml',
          destination: `${DJANGO_BACKEND}/sitemap-episodes:id.xml`,
        },
        {
          source: '/sitemap-static.xml',
          destination: `${DJANGO_BACKEND}/sitemap-static.xml`,
        },
        {
          source: '/sitemap-podcasts:id.xml',
          destination: `${DJANGO_BACKEND}/sitemap-podcasts:id.xml`,
        }
      ],
      afterFiles: [],
      fallback: [],
    }
  },
  async redirects() {
    return [
      {
        source: '/login',
        destination: '/auth',
        permanent: true,
      },
      {
        source: '/signup',
        destination: '/auth',
        permanent: true,
      },
    ]
  },
  async headers() {
    return [
      {
        source: '/:path*',
        headers: [
          {
            key: 'Strict-Transport-Security',
            value: 'max-age=63072000; includeSubDomains; preload'
          },
          // Pages are not meant to be shown inside another site's frame.
          { key: 'Content-Security-Policy', value: "frame-ancestors 'self'" },
          { key: 'X-Frame-Options', value: 'SAMEORIGIN' },
          { key: 'X-Content-Type-Options', value: 'nosniff' },
          { key: 'Referrer-Policy', value: 'strict-origin-when-cross-origin' }
        ]
      }
    ]
  }
};

export default withBundleAnalyzer(nextConfig);
