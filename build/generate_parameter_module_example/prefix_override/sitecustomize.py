import sys
if sys.prefix == '/usr':
    sys.real_prefix = sys.prefix
    sys.prefix = sys.exec_prefix = '/home/simhatel-user/kinova_vla_teleop/install/generate_parameter_module_example'
