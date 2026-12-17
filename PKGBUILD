# Before publishing this (for example on the AUR), add a Maintainer line, url
# and license. They are not needed for installing it yourself.

pkgname=prcool
pkgver=0.1.0
pkgrel=1
pkgdesc='Terminal list of the GitHub pull requests that need your attention'
arch=('any')
depends=('python' 'github-cli' 'xdg-utils')
source=('prcool.py' 'test_prcool.py' 'README.md')
# PLACEHOLDER: no checksums have been computed yet. `updpkgsums` (from
# pacman-contrib) replaces this line with the real ones.
sha256sums=('5fbfb7d64016512e53c22460166baf2259b60f0a7a35865c64036be7a4d7c997'
            '945bf6a8163d8a9914329be1d80d3efaadb542e4987bb2822c548fc6fb4f034a'
            '5efb27c66ccba57184e8bc2a178e29565c238a596be537db2ff3e2878cc6739b')

pkgver() {
  cd "$srcdir"
  sed -n 's/^VERSION = "\(.*\)"$/\1/p' prcool.py
}

check() {
  cd "$srcdir"
  python -m unittest -v test_prcool
}

package() {
  cd "$srcdir"
  install -Dm755 prcool.py "$pkgdir/usr/bin/prcool"
  install -Dm644 README.md "$pkgdir/usr/share/doc/prcool/README.md"
}
