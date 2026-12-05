<?php
// Test helper: php mirror_cli.php <db> <sources,csv> fetch|search|info [arg]
declare(strict_types=1);
error_reporting(E_ALL);
set_error_handler(static function (int $n, string $m) { throw new ErrorException($m); });
require dirname(__DIR__, 2) . '/integration/MirrorSource.php';
use Tellidar\Data\MirrorSource;
[$_, $db, $sources, $cmd] = $argv;
$arg = $argv[4] ?? '';
$m = MirrorSource::open($db, explode(',', $sources));
if ($m === null) {
    echo json_encode(['error' => 'no mirror']);
    exit(0);
}
$res = match ($cmd) {
    'fetch' => $m->fetch($arg),
    'search' => array_map(static fn($r) => ['barcode' => $r['barcode'], 'source' => $r['source'],
        'name' => $r['product']['product_name_ar'] ?? $r['product']['product_name'] ?? $r['product']['product_name_en'] ?? null], $m->search($arg, 24)),
    'info' => $m->info(),
};
echo json_encode($res, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
