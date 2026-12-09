include $(TOPDIR)/rules.mk

PKG_NAME:=python3-uvloop
PKG_VERSION:=0.24.0
PKG_RELEASE:=3

PYPI_NAME:=uvloop
PKG_HASH:=5249873ab53a31c2593c5edcfe0cbb334c733b3f15740e0b8576bb3b66c7ce3b

PKG_MAINTAINER:=Ignacio Santolin <ignacio.santolin@gmail.com>
PKG_LICENSE:=MIT
PKG_LICENSE_FILES:=LICENSE
# PKG_BUILD_DEPENDS pre-injected into hostpkg

# Force usage of system libuv (provided by DEPENDS:=+libuv)
PYTHON3_PKG_BUILD_VARS+=UVLOOP_USE_SYSTEM_LIBUV=1 UVLOOP_BUILD_LIBUV=0 LIBUV_CONFIGURE_HOST=$(GNU_TARGET_NAME)

include $(TOPDIR)/feeds/packages/lang/python/pypi.mk

include $(INCLUDE_DIR)/package.mk
include $(TOPDIR)/feeds/packages/lang/python/python3-package.mk

TARGET_CFLAGS += -I$(STAGING_DIR)/usr/include -I$(STAGING_DIR)/usr/include/python$(PYTHON3_VERSION)
TARGET_LDFLAGS += -L$(STAGING_DIR)/usr/lib

define Package/python3-uvloop
	SECTION:=lang
	CATEGORY:=Languages
	SUBMENU:=Python
	TITLE:=Ultra fast asyncio event loop (v0.23.0)
	URL:=https://github.com/MagicStack/uvloop
	DEPENDS:=+python3 +libuv
endef

define Package/python3-uvloop/description
 uvloop is a fast, drop-in replacement of the built-in asyncio event loop.
 uvloop is implemented in Cython and uses libuv under the hood.
endef

define Build/Compile
	UVLOOP_USE_SYSTEM_LIBUV=1 $(call Py3Build/Compile)
endef

$(eval $(call Py3Package,python3-uvloop))
$(eval $(call BuildPackage,python3-uvloop))