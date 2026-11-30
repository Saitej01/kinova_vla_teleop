from setuptools import find_packages, setup

package_name = 'omega_teleop'

setup(
    name=package_name,
    version='0.0.0',
    packages=find_packages(exclude=['test']),
    data_files=[
        ('share/ament_index/resource_index/packages',
            ['resource/' + package_name]),
        ('share/' + package_name, ['package.xml']),
        ('share/' + package_name + '/launch', ['launch/twist_teleop.launch.py']),
    ],
    install_requires=['setuptools'],
    zip_safe=True,
    maintainer='simhatel-user',
    maintainer_email='simhatel-user@todo.todo',
    description='TODO: Package description',
    license='TODO: License declaration',
    extras_require={
        'test': [
            'pytest',
        ],
    },
    entry_points={
        'console_scripts': [
            'omega_tcp_reader = omega_teleop.omega_tcp_reader:main',
            'omega_position_teleop = omega_teleop.omega_position_teleop:main',
            'keyboard_clutch = omega_teleop.keyboard_clutch:main',
            'omega_velocity_teleop = omega_teleop.omega_velocity_teleop:main',
            'omega_twist_teleop = omega_teleop.omega_twist_teleop:main',
            'episode_manager = omega_teleop.episode_manager:main',
            'go_home = omega_teleop.go_home:main',
        ],
    },
)
