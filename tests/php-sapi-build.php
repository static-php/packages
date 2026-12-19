<?php

declare(strict_types=1);

use StaticPHP\Package\TargetPackage;
use staticphp\hook\BuildPhpSapis;
use staticphp\util\SpcAutoload;
use Symfony\Component\Process\Process;

$loader = require dirname(__DIR__) . '/vendor/autoload.php';
SpcAutoload::configure($loader);
require_once dirname(__DIR__) . '/src/hook/BuildPhpSapis.php';

$root = sys_get_temp_dir() . '/spp-sapis-' . bin2hex(random_bytes(8));
mkdir($root, 0700);
$package = new class($root) extends TargetPackage {
    public function __construct(private string $source) { parent::__construct('php', 'target'); }
    public function getSourceDir(): string { return $this->source; }
};
$makefile = <<<'MAKE'
PHP_BINARIES = cli cgi fpm
OVERALL_TARGET = libphp.la
LIBPHP_CFLAGS = -shared
PHP_GLOBAL_OBJS = core.lo
PHP_SAPI_OBJS = embed.lo cli.lo
cli: php
cgi: php-cgi
fpm: php-fpm
php: core.lo cli.lo
php-cgi: core.lo cgi.lo
php-fpm: core.lo fpm.lo
libphp.la: $(PHP_GLOBAL_OBJS) $(PHP_SAPI_OBJS)
php php-cgi php-fpm libphp.la:
	@echo $(MAKECMDGOALS) >> $@
install-sapi: $(OVERALL_TARGET)
install-modules: module.lo
%.lo:
	@sh libtool > $@
	@echo $@ >> compiled
MAKE;
$libtool = <<<'SH'
pic_flag=" -fPIC -DPIC"
echo "$pic_flag"
SH;
$hook = new BuildPhpSapis();
$make = static fn (string ...$targets) => (new Process(['make', '-j4', ...$targets], $root))->mustRun();
try {
    $config = (new Process([PHP_BINARY, __DIR__ . '/glibc-build-config.php', '--type=rpm', '--json']))->mustRun();
    $env = json_decode($config->getOutput(), true, flags: JSON_THROW_ON_ERROR)['extra-env'];
    if (!empty($env['SPC_CMD_VAR_PHP_MAKE_EXTRA_CFLAGS_LIBPHP'])) {
        throw new RuntimeException('Separate libphp CFLAGS trigger a second make clean in SPC');
    }
    if (!str_contains($env['SPC_CMD_VAR_PHP_MAKE_EXTRA_LDFLAGS_LIBPHP'], '-Wc,-ftls-model=initial-exec')) {
        throw new RuntimeException('libphp must retain initial-exec TLS at LTO link time');
    }
    file_put_contents($root . '/Makefile', $makefile);
    file_put_contents($root . '/libtool', $libtool);
    $hook->configureMake($package, true);
    if (file_get_contents($root . '/Makefile') !== $makefile || file_get_contents($root . '/libtool') !== $libtool) {
        throw new RuntimeException('Bootstrap CLI must run independently');
    }
    $hook->configureMake($package);
    $hook->configureMake($package);
    $make('cli');
    $make('cgi');
    $make('fpm');
    $make('install-sapi', 'install-modules');
    foreach (['php', 'php-cgi', 'php-fpm', 'libphp.la'] as $output) {
        if (trim(file_get_contents($root . '/' . $output)) !== 'cli') {
            throw new RuntimeException("Expected $output to link only during the first make");
        }
    }
    $compiled = file($root . '/compiled', FILE_IGNORE_NEW_LINES);
    sort($compiled);
    if ($compiled !== ['cgi.lo', 'cli.lo', 'core.lo', 'embed.lo', 'fpm.lo', 'module.lo']) {
        throw new RuntimeException('Expected one compile per object');
    }
    foreach ($compiled as $object) {
        $embed = in_array($object, ['core.lo', 'embed.lo', 'cli.lo'], true);
        $expected = '-fPIC -DPIC' . ($embed ? ' -ftls-model=initial-exec' : '');
        if (trim(file_get_contents($root . '/' . $object)) !== $expected) {
            throw new RuntimeException("Incorrect PIC flags for $object");
        }
    }
    foreach (['php-fpm', 'php-cgi', 'libphp.la'] as $output) {
        unlink($root . '/' . $output);
    }
    $make('cli', 'PHP_BINARIES=cli fpm', 'OVERALL_TARGET=');
    if (!is_file($root . '/php-fpm') || is_file($root . '/php-cgi') || is_file($root . '/libphp.la')) {
        throw new RuntimeException('Filtered build included an unrequested SAPI');
    }
    echo "Passed combined PHP SAPI build and libphp flag isolation.\n";
} finally {
    foreach (glob($root . '/*') as $path) {
        unlink($path);
    }
    rmdir($root);
}
