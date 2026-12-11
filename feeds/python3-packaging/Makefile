include $(TOPDIR)/rules.mk

PKG_NAME:=python3-packaging
PKG_VERSION:=26.4
PKG_RELEASE:=1

PYPI_NAME:=packaging
PKG_HASH:=c4b671c41ddb9bf26e543c37723610d28fb6bf7affc4da17cf048d419d2c062a

PKG_MAINTAINER:=Ignacio Santolin <ignacio.santolin@gmail.com>
PKG_LICENSE:=Apache-2.0 OR BSD-2-Clause
PKG_LICENSE_FILES:=LICENSE LICENSE.APACHE LICENSE.BSD

# PKG_BUILD_DEPENDS pre-injected into hostpkg

include $(TOPDIR)/feeds/packages/lang/python/pypi.mk
include $(INCLUDE_DIR)/package.mk
include $(TOPDIR)/feeds/packages/lang/python/python3-package.mk

define Package/python3-packaging
  SECTION:=lang
  CATEGORY:=Languages
  SUBMENU:=Python
  TITLE:=Core utilities for Python packages
  URL:=https://github.com/pypa/packaging
  DEPENDS:=+python3-light
endef

define Package/python3-packaging/description
  Core utilities for Python packages.
endef

$(eval $(call Py3Package,python3-packaging))
$(eval $(call BuildPackage,python3-packaging))
