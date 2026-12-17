<?php

declare(strict_types=1);

namespace staticphp\hook;

use Package\Target\php as PhpTarget;
use StaticPHP\Attribute\Package\BeforeStage;
use StaticPHP\Package\PackageInstaller;
use StaticPHP\Package\PhpExtensionPackage;
use StaticPHP\Package\TargetPackage;
use staticphp\util\ConsumerSnapshot;
use staticphp\util\ExtMeta;

require_once dirname(__DIR__) . '/util/ConsumerSnapshot.php';
require_once dirname(__DIR__) . '/util/BuildPayload.php';

final class ReuseConsumerExtensions
{
    #[BeforeStage('php', [PhpTarget::class, 'makeForUnix'], 'php')]
    public function omitCachedMakeTargets(TargetPackage $package): void
    {
        if ($dir = getenv('SPP_PATCH_COMPONENTS')) {
            $reuse = json_decode(file_get_contents($dir . '/patch.json'), true, flags: JSON_THROW_ON_ERROR)['components'];
            $path = $package->getSourceDir() . '/Makefile';
            // Keep individual link rules for later module-only builds.
            file_put_contents($path, preg_replace_callback('/^PHP_MODULES\s*=.*$/m', static fn ($line) =>
                str_replace(array_map(static fn ($name) => '$(phplibdir)/' . $name . '.la', array_keys($reuse)), '', $line[0]), file_get_contents($path)));
        }
    }

    #[BeforeStage('php', [PhpTarget::class, 'unixBuildSharedExt'], 'php')]
    public function preserveResolvedExtensions(PackageInstaller $installer): void
    {
        $snapshot = ConsumerSnapshot::active(BUILD_ROOT_PATH);
        if ($dir = getenv('SPP_PATCH_COMPONENTS')) {
            $patch = json_decode(file_get_contents($dir . '/patch.json'), true, flags: JSON_THROW_ON_ERROR);
            $header = file_get_contents(BUILD_ROOT_PATH . '/include/php/Zend/zend_modules.h');
            if (!preg_match('/^\s*#\s*define\s+ZEND_MODULE_API_NO\s+(\d+)/m', $header, $api) || $api[1] !== $patch['module_api']) {
                throw new \RuntimeException('Incompatible PHP patch module API');
            }
            foreach ($patch['files'] as $path => $identity) {
                $target = BUILD_ROOT_PATH . '/' . $path;
                if (!is_dir(dirname($target))) {
                    mkdir(dirname($target), 0755, true);
                }
                if (file_exists($target) || is_link($target) || !rename($dir . '/' . $path, $target)) {
                    throw new \RuntimeException('Cannot restore cached PHP component: ' . $path);
                }
            }
        } elseif ($snapshot === null) {
            return;
        }
        $snapshot?->restore();
        foreach ($installer->getResolvedPackages(PhpExtensionPackage::class) as $extension) {
            $name = $extension->getExtensionName();
            if (!$extension->isBuildShared() || ($snapshot ? $snapshot->isSelected($name) : !isset($patch['components'][$name])) || ExtMeta::isAddon($name)) {
                continue;
            }
            $snapshot?->verifyExtension($name);
            if (isset($patch)) {
                symlink(basename($patch['components'][$name]), BUILD_MODULES_PATH . '/' . $name . '.so');
            }
            $extension->addStage('build', static function (): void {});
            $extension->setBuildWithPhp(false);
            $extension->setOutput('Verified reused shared extension', BUILD_MODULES_PATH . '/' . $name . '.so');
            logger()->info('CONSUMER_REUSE verified existing shared extension ' . $name);
        }
    }
}
