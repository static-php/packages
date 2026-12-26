<?php

declare(strict_types=1);

use staticphp\util\TwigRenderer;
use Symfony\Component\Process\Process;
use Symfony\Component\Yaml\Yaml;

require dirname(__DIR__) . '/vendor/autoload.php';

$options = getopt('', ['type:', 'json']);
if (isset($options['type'])) {
    define('BASE_PATH', dirname(__DIR__));
    define('SPP_TYPE', $options['type']);
    define('SPP_PREFIX', '-zts');
    define('SPP_PHP_VERSION', '8.6');
    define('SPP_TARGET', null);
    function getSharedLibrarySuffix(): string { return '-zts-86'; }
    foreach (['x86_64', 'aarch64'] as $arch) {
        foreach (['8.2', '8.3', '8.4', '8.5', '8.6'] as $version) {
            $build = Yaml::parse(TwigRenderer::renderCraftTemplate($version, $arch))['build-options'];
            $jit = SPP_TYPE !== 'apk' || $arch !== 'x86_64' || version_compare($version, '8.5', '>=');
            if (($build['pgo-train'] ?? []) !== ['hooks'] || ($build['pgo-jit'] ?? false) !== $jit) {
                throw new RuntimeException("Unexpected PGO training for PHP $version on $arch in " . SPP_TYPE);
            }
        }
    }
    $sapis = ['cli', 'cgi', 'fpm', 'embed', 'frankenphp'];
    $filtered = Yaml::parse(TwigRenderer::renderCraftTemplate('8.6', 'aarch64', $sapis));
    if ($filtered['sapi'] !== implode(',', $sapis) || !empty($filtered['shared-extensions'])
        || $filtered['build-options']['pgo-train'] !== ['hooks']) {
        throw new RuntimeException('SAPI-only training must not add shared extension targets');
    }
    foreach (['cli' => '0', 'cgi' => '0', 'fpm' => '1', 'embed' => '1', 'frankenphp' => '1'] as $sapi => $expected) {
        $single = Yaml::parse(TwigRenderer::renderCraftTemplate('8.6', 'aarch64', [$sapi]));
        if ($single['extra-env']['SPP_PGO_SYMFONY'] !== $expected || $single['build-options']['pgo-train'] !== ['hooks']) {
            throw new RuntimeException("Unexpected PGO workload selection for $sapi");
        }
    }
    $sdk = Yaml::parse(TwigRenderer::renderCraftTemplate('8.6', 'x86_64', libraries: ['zlib']))['build-options'];
    if (isset($sdk['pgo-train']) || isset($sdk['pgo-jit'])) {
        throw new RuntimeException('An SDK-only build cannot train PHP');
    }
    $configuration = TwigRenderer::renderCraftTemplate('8.6', 'x86_64', null, '8.6.0RC4');
    echo isset($options['json']) ? json_encode(Yaml::parse($configuration), JSON_THROW_ON_ERROR) : $configuration;
    exit;
}

$configurations = [];
foreach (['rpm', 'deb', 'apk'] as $type) {
    $process = new Process([PHP_BINARY, __FILE__, '--type=' . $type]);
    $process->mustRun();
    $configurations[$type] = Yaml::parse($process->getOutput());
}
if ($configurations['rpm'] !== $configurations['deb']) {
    throw new RuntimeException('Package format changed common glibc compiler flags or compiled lookup paths');
}
foreach ($configurations as $type => $configuration) {
    foreach (['SPC_DEFAULT_CFLAGS', 'SPC_DEFAULT_CXXFLAGS'] as $name) {
        if (!preg_match('/(?:^| )-g(?: |$)/', $configuration['extra-env'][$name])
            || preg_match('/(?:^| )-gdwarf-[0-9]+(?: |$)/', $configuration['extra-env'][$name])) {
            throw new RuntimeException("{$type} libraries need debug information using the compiler's default DWARF format");
        }
    }
}
$config = $configurations['rpm'];
if ($config['build-options']['with-shared-libdir'] !== '/usr/lib/php-zts/lib'
    || $config['extra-env']['EXTENSION_DIR'] !== '/usr/lib/php-zts/modules'
    || $config['extra-env']['PHP_BUILD_SYSTEM'] !== 'Red Hat Enterprise Linux 8'
    || !str_contains($config['extra-env']['SPC_DEFAULT_CFLAGS'], '_FORTIFY_SOURCE=2')
    || str_contains($config['extra-env']['SPC_DEFAULT_CFLAGS'], '-march=x86-64-v')
    || str_contains($config['extra-env']['SPC_DEFAULT_LDFLAGS'], 'pack-relative-relocs')
    || !str_contains($config['extra-env']['SPC_EXTRA_PHP_VARS'], 'php_cv_func_copy_file_range=yes')) {
    throw new RuntimeException('Common glibc producer lost its EL8 CPU/glibc/loader/configure baseline');
}
if ($configurations['apk']['extra-env']['SPC_LIBC'] !== 'musl'
    || isset($configurations['apk']['extra-env']['OPENSSLDIR'])
    || str_contains($configurations['apk']['extra-env']['SPC_DEFAULT_CFLAGS'], 'redhat-hardened')) {
    throw new RuntimeException('Alpine no longer uses its native musl build profile');
}
echo "Passed identical RPM/DEB EL8 build flags, canonical lookup paths and separate Alpine musl profile.\n";
