import { BlockList, isIP } from 'node:net';

// Address ranges that are not on the public internet.
const reserved = new BlockList();
for (const [network, prefix] of [
  ['0.0.0.0', 8],
  ['10.0.0.0', 8],
  ['100.64.0.0', 10],
  ['127.0.0.0', 8],
  ['169.254.0.0', 16],
  ['172.16.0.0', 12],
  ['192.0.0.0', 24],
  ['192.0.2.0', 24],
  ['192.168.0.0', 16],
  ['198.18.0.0', 15],
  ['198.51.100.0', 24],
  ['203.0.113.0', 24],
  ['224.0.0.0', 3],
] as const) {
  reserved.addSubnet(network, prefix, 'ipv4');
}

// Public IPv6 is 2000::/3, less the documentation and 6to4 ranges.
const global6 = new BlockList();
global6.addSubnet('2000::', 3, 'ipv6');
const reserved6 = new BlockList();
reserved6.addSubnet('2001::', 23, 'ipv6');
reserved6.addSubnet('2001:db8::', 32, 'ipv6');
reserved6.addSubnet('2002::', 16, 'ipv6');

const INTERNAL_SUFFIXES = ['.localhost', '.local', '.internal', '.home.arpa', '.ts.net'];

export function isPublicAddress(address: string): boolean {
  switch (isIP(address)) {
    case 4:
      return !reserved.check(address, 'ipv4');
    case 6:
      return global6.check(address, 'ipv6') && !reserved6.check(address, 'ipv6');
    default:
      return false;
  }
}

/**
 * Whether a URL's host may be fetched, judged by the URL alone. A name that
 * passes still has to resolve to public addresses when it is connected to.
 */
export function isAllowedHost(
  hostname: string,
  isAllowedAddress: (address: string) => boolean = isPublicAddress
): boolean {
  const host = hostname.replace(/^\[|\]$/g, '').replace(/\.+$/, '');
  if (isIP(host)) return isAllowedAddress(host);
  // A name without a dot is a machine or container on the local network.
  return host.includes('.') && !INTERNAL_SUFFIXES.some((s) => host.endsWith(s));
}
